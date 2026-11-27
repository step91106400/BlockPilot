package dev.blockpilot.bridge;

import com.google.gson.Gson;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import net.minecraft.client.Minecraft;

import java.io.IOException;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;

/**
 * Loopback-only JSON-RPC endpoint.
 *   GET  /health            -> {"ok":true} (no auth)
 *   POST /rpc  {"method": "...", "params": {...}}  with header "Authorization: Bearer <token>"
 * Every handler runs on the client thread.
 */
final class HttpBridge {
    private static final Gson GSON = new Gson();
    private final BridgeConfig config;

    HttpBridge(BridgeConfig config) {
        this.config = config;
    }

    private HttpServer server;
    int port;                        // the port actually bound (config.port, or a later one if taken)
    private java.nio.file.Path instanceFile;

    static final int PORT_TRIES = 20;

    /** Must be called on shutdown: the server's dispatcher thread is non-daemon and would keep the JVM alive. */
    void stop() {
        if (server != null) server.stop(0);
        try {
            if (instanceFile != null) java.nio.file.Files.deleteIfExists(instanceFile);
        } catch (IOException ignored) {
        }
    }

    /**
     * Binds config.port, or the next free one when another game (a second window or account) already holds it,
     * so opening another game never breaks this one. Each running game lists itself in
     * config/blockpilot-instances/<pid>.json; the runtime finds the right one by asking each for its player.
     */
    void start() throws IOException {
        IOException last = null;
        for (int p = config.port; p < config.port + PORT_TRIES && server == null; p++) {
            try {
                server = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), p), 0);
                port = p;
            } catch (java.net.BindException e) {
                last = e;
            }
        }
        if (server == null) throw last != null ? last : new IOException("no free port");
        server.setExecutor(Executors.newFixedThreadPool(4, r -> {
            Thread t = new Thread(r, "blockpilot-http");
            t.setDaemon(true);
            return t;
        }));
        server.createContext("/health", ex -> respond(ex, 200, ok(new JsonObject())));
        server.createContext("/rpc", this::handleRpc);
        server.start();
        writeInstanceFile();
    }

    private void writeInstanceFile() {
        try {
            java.nio.file.Path dir = net.fabricmc.loader.api.FabricLoader.getInstance().getConfigDir().resolve("blockpilot-instances");
            java.nio.file.Files.createDirectories(dir);
            try (var files = java.nio.file.Files.list(dir)) {      // drop files left by games that crashed
                files.forEach(f -> {
                    String n = f.getFileName().toString().replace(".json", "");
                    try {
                        if (ProcessHandle.of(Long.parseLong(n)).isEmpty()) java.nio.file.Files.deleteIfExists(f);
                    } catch (NumberFormatException | IOException ignored) {
                    }
                });
            }
            long pid = ProcessHandle.current().pid();
            JsonObject o = new JsonObject();
            o.addProperty("port", port);
            o.addProperty("pid", pid);
            o.addProperty("started", System.currentTimeMillis() / 1000);
            instanceFile = dir.resolve(pid + ".json");
            java.nio.file.Files.writeString(instanceFile, GSON.toJson(o));
        } catch (IOException e) {
            BlockPilotMod.LOG.warn("could not write the instance file", e);
        }
    }

    private void handleRpc(HttpExchange ex) throws IOException {
        RequestDeadline deadline = null;
        try {
            if (!"POST".equals(ex.getRequestMethod())) {
                respond(ex, 405, error("METHOD_NOT_ALLOWED", "use POST"));
                return;
            }
            String auth = ex.getRequestHeaders().getFirst("Authorization");
            if (auth == null || !MessageDigest.isEqual(auth.getBytes(StandardCharsets.UTF_8),
                    ("Bearer " + config.token).getBytes(StandardCharsets.UTF_8))) {
                respond(ex, 401, error("UNAUTHORIZED", "bad or missing token"));
                return;
            }
            JsonObject req = JsonParser.parseString(new String(ex.getRequestBody().readAllBytes(), StandardCharsets.UTF_8)).getAsJsonObject();
            String method = req.get("method").getAsString();
            JsonObject params = req.has("params") && req.get("params").isJsonObject() ? req.getAsJsonObject("params") : new JsonObject();
            long now = System.currentTimeMillis();
            long expires = req.has("deadline_ms") ? req.get("deadline_ms").getAsLong() : now + 10_000L;
            deadline = new RequestDeadline(Math.min(expires, now + 10_000L));
            RequestDeadline pending = deadline;

            // The runtime names the player it means to drive; another account's game refuses, so a window that
            // took over a freed port can never receive commands meant for someone else.
            String expect = ex.getRequestHeaders().getFirst("X-BlockPilot-Player");
            CompletableFuture<JsonElement> fut = Minecraft.getInstance().submit(() -> {
                if (!pending.begin(System.currentTimeMillis()))
                    throw new RpcException("REQUEST_EXPIRED", "request expired before execution; nothing was changed");
                var pl = Minecraft.getInstance().player;
                if (expect != null && !expect.isBlank() && pl != null && !pl.getGameProfile().name().equalsIgnoreCase(expect))
                    throw new RpcException("WRONG_PLAYER", "this game is logged in as " + pl.getGameProfile().name());
                return Rpc.dispatch(method, params);
            });
            JsonElement result = fut.get(10, TimeUnit.SECONDS);
            respond(ex, 200, ok(result));
        } catch (TimeoutException e) {
            boolean notStarted = deadline != null && deadline.expireBeforeStart();
            respond(ex, 504, error(notStarted ? "REQUEST_EXPIRED" : "ACTION_UNCONFIRMED",
                notStarted ? "client thread was busy; request invalidated before execution"
                           : "request started but its result was not received; do not replay it blindly"));
        } catch (Exception e) {
            Throwable cause = e.getCause() != null ? e.getCause() : e;
            if (cause instanceof RpcException re) {
                respond(ex, 200, error(re.code, re.getMessage()));
            } else {
                BlockPilotMod.LOG.warn("rpc failed", cause);
                respond(ex, 500, error("INTERNAL", cause.toString()));
            }
        }
    }

    private static JsonObject ok(JsonElement result) {
        JsonObject o = new JsonObject();
        o.addProperty("ok", true);
        o.add("result", result);
        return o;
    }

    private static JsonObject error(String code, String message) {
        JsonObject o = new JsonObject();
        o.addProperty("ok", false);
        JsonObject err = new JsonObject();
        err.addProperty("code", code);
        err.addProperty("message", message);
        o.add("error", err);
        return o;
    }

    private static void respond(HttpExchange ex, int status, JsonObject body) throws IOException {
        byte[] bytes = GSON.toJson(body).getBytes(StandardCharsets.UTF_8);
        ex.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
        ex.sendResponseHeaders(status, bytes.length);
        try (OutputStream os = ex.getResponseBody()) {
            os.write(bytes);
        }
    }
}

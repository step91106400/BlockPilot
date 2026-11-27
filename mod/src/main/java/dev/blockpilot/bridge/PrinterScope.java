package dev.blockpilot.bridge;

import com.google.gson.JsonObject;
import fi.dy.masa.litematica.world.SchematicWorldHandler;
import fi.dy.masa.litematica.world.WorldSchematic;
import net.minecraft.client.Minecraft;
import net.minecraft.client.multiplayer.ClientLevel;
import net.minecraft.core.BlockPos;

/** The active range and the generation attached to each delayed Hana click. */
public final class PrinterScope {
    public interface Installed {}

    private static final String HANA = "me.aleksilassila.litematica.printer.";
    private static volatile Session active;
    private static final ThreadLocal<QueuedTarget> enqueueing = new ThreadLocal<>();

    private record Session(PrintBounds bounds, ClientLevel world, WorldSchematic schematic, JsonObject placement) {}
    public record QueuedTarget(Object generation, BlockPos target) {}

    private PrinterScope() {}

    static boolean supported() {
        try {
            for (String name : new String[]{"handler.ModuleSelectionScope",
                    "handler.handlers.print.PrintPlacementExecutor", "printer.ActionManager"}) {
                if (!Installed.class.isAssignableFrom(Class.forName(HANA + name, false, PrinterScope.class.getClassLoader()))) {
                    return false;
                }
            }
            return true;
        } catch (ClassNotFoundException | LinkageError e) {
            return false;
        }
    }

    static void begin(JsonObject requested) {
        if (!supported()) throw new RpcException("BRIDGE_UPGRADE_REQUIRED", "Hana printer range guard is not installed");
        PrintBounds bounds;
        try {
            bounds = new PrintBounds(Json.reqInt(requested, "x1"), Json.reqInt(requested, "y_min"),
                    Json.reqInt(requested, "z1"), Json.reqInt(requested, "x2"),
                    Json.reqInt(requested, "y_max"), Json.reqInt(requested, "z2"));
        } catch (IllegalArgumentException e) {
            throw new RpcException("BAD_PARAMS", e.getMessage());
        }
        JsonObject placement = requested.getAsJsonObject("placement");
        if (placement == null || !LitematicaAdapter.matchesPlacement(placement, bounds)) {
            throw new RpcException("BUILD_CHANGED", "the scope no longer matches the enabled placement");
        }
        Minecraft mc = Minecraft.getInstance();
        if (!Safety.INSTANCE.leaseActive()) throw new RpcException("CONTROL_NOT_ARMED", "a scoped printer needs an active job");
        var schematic = SchematicWorldHandler.getSchematicWorld();
        if (!chunksLoaded(mc.level, schematic, placement, bounds)) {
            throw new RpcException("REGION_UNLOADED", "world or projection chunks in the printer range are missing");
        }
        Session previous = active;
        if (previous == null || !previous.bounds.equals(bounds) || previous.world != mc.level || previous.schematic != schematic
                || !previous.placement.equals(placement)) {
            active = new Session(bounds, mc.level, schematic, placement.deepCopy());
        }
    }

    static int unloadedMargin(ClientLevel world, int x1, int x2, int z1, int z2) {
        int missing = 0;
        for (int z = (z1 - 1) >> 4; z <= ((z2 + 1) >> 4); z++) {
            for (int x = (x1 - 1) >> 4; x <= ((x2 + 1) >> 4); x++) {
                if (world == null || !world.hasChunk(x, z)) missing++;
            }
        }
        return missing;
    }

    static void clear() {
        active = null;
    }

    static boolean active() {
        return active != null;
    }

    private static boolean chunksLoaded(ClientLevel world, WorldSchematic schematic, JsonObject placement, PrintBounds scope) {
        return unloadedMargin(world, scope.minX(), scope.maxX(), scope.minZ(), scope.maxZ()) == 0
                && LitematicaAdapter.projectionChunksLoaded(Json.reqString(placement, "name"), scope, schematic);
    }

    private static boolean ready(Session session, Minecraft mc) {
        PrintBounds bounds = session.bounds;
        return !BlockPilotMod.paused && Safety.INSTANCE.leaseActive() && !Safety.INSTANCE.isActive()
                && mc.player != null && mc.level == session.world
                && SchematicWorldHandler.getSchematicWorld() == session.schematic
                && LitematicaAdapter.matchesPlacement(session.placement, bounds)
                && chunksLoaded(mc.level, session.schematic, session.placement, bounds);
    }

    static void tick(Minecraft mc) {
        Session session = active;
        if (session != null && !ready(session, mc)) {
            PrinterAdapter.stopQuietly();
            BlockPilotMod.CONTROL.cancel(mc, "printer range changed or lost chunks");
        }
    }

    public static PrintBounds bounds() {
        Session session = active;
        return session == null ? null : session.bounds;
    }

    public static boolean contains(BlockPos pos) {
        PrintBounds bounds = bounds();
        return bounds == null || bounds.contains(pos.getX(), pos.getY(), pos.getZ());
    }

    public static boolean targetReady(BlockPos target) {
        Session session = active;
        if (session == null) return true;
        return contains(target) && ready(session, Minecraft.getInstance())
                && session.schematic.hasChunk(target.getX() >> 4, target.getZ() >> 4);
    }

    public static void enqueue(BlockPos target) {
        Session session = active;
        if (session != null) enqueueing.set(new QueuedTarget(session, target.immutable()));
    }

    public static QueuedTarget queuedTarget() {
        return enqueueing.get();
    }

    public static void finishEnqueue() {
        enqueueing.remove();
    }

    public static boolean canSend(QueuedTarget click) {
        return click == null ? active == null : click.generation == active && targetReady(click.target);
    }
}

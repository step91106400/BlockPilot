package dev.blockpilot.bridge;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import net.fabricmc.loader.api.FabricLoader;

import java.nio.file.Files;
import java.nio.file.Path;
import java.security.SecureRandom;
import java.util.HexFormat;

/** Stored at config/blockpilot-bridge.json; the agent runtime reads the token from the same file. */
public final class BridgeConfig {
    public int port = 25580;
    public String token = "";
    public boolean allowChat = false;
    public boolean disablePauseOnLostFocus = true;
    public int maxBlocksPerQuery = 4096;
    public int maxVoxelVolume = 1_000_000;
    public int maxVerifyVolume = 4_000_000;
    // Safety reflexes (only active while an agent job holds the lease)
    public String flyCommand = "fly";
    public float safetyLowHealth = 8f;
    public int safetyEatBelowFood = 14;
    public double safetyMeleeRadius = 6;
    public double safetyCreeperRadius = 7;
    public double safetyRangedRadius = 16;

    static BridgeConfig loadOrCreate() {
        Path file = FabricLoader.getInstance().getConfigDir().resolve("blockpilot-bridge.json");
        Gson gson = new GsonBuilder().setPrettyPrinting().create();
        BridgeConfig cfg = new BridgeConfig();
        try {
            if (Files.exists(file)) cfg = gson.fromJson(Files.readString(file), BridgeConfig.class);
            if (cfg.token == null || cfg.token.isBlank()) {
                byte[] raw = new byte[24];
                new SecureRandom().nextBytes(raw);
                cfg.token = HexFormat.of().formatHex(raw);
            }
            Files.writeString(file, gson.toJson(cfg));
        } catch (Exception e) {
            BlockPilotMod.LOG.error("Could not read/write {}", file, e);
        }
        return cfg;
    }
}

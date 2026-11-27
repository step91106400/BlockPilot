package dev.blockpilot.bridge;

import com.mojang.blaze3d.platform.InputConstants;
import net.fabricmc.api.ClientModInitializer;
import net.fabricmc.fabric.api.client.event.lifecycle.v1.ClientLifecycleEvents;
import net.fabricmc.fabric.api.client.event.lifecycle.v1.ClientTickEvents;
import net.fabricmc.fabric.api.client.keymapping.v1.KeyMappingHelper;
import net.fabricmc.fabric.api.client.message.v1.ClientReceiveMessageEvents;
import net.minecraft.client.KeyMapping;
import net.minecraft.client.Minecraft;
import net.minecraft.network.chat.Component;
import net.minecraft.resources.Identifier;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

public final class BlockPilotMod implements ClientModInitializer {
    public static final Logger LOG = LoggerFactory.getLogger("blockpilot-bridge");
    private static final int GLFW_KEY_F7 = 296;

    public static BridgeConfig config;
    public static final ChatLog CHAT = new ChatLog(300);
    public static final Control CONTROL = new Control();
    /** Pause/resume kill switch; default F7, rebindable under Options > Controls > BlockPilot. */
    public static KeyMapping PAUSE_KEY;

    /** Set by the kill-switch key; while true every control RPC is refused. */
    public static volatile boolean paused = false;
    private boolean appliedFocusOption = false;

    @Override
    public void onInitializeClient() {
        config = BridgeConfig.loadOrCreate();
        PAUSE_KEY = KeyMappingHelper.registerKeyMapping(new KeyMapping("key.blockpilot.pause", InputConstants.Type.KEYSYM,
            GLFW_KEY_F7, KeyMapping.Category.register(Identifier.fromNamespaceAndPath("blockpilot", "main"))));
        ClientReceiveMessageEvents.GAME.register((msg, overlay) -> {
            if (!overlay) CHAT.add("game", msg.getString());
        });
        ClientReceiveMessageEvents.CHAT.register((msg, signed, sender, params, ts) ->
            CHAT.add("chat", msg.getString()));
        ClientTickEvents.END_CLIENT_TICK.register(this::onTick);
        try {
            HttpBridge bridge = new HttpBridge(config);
            bridge.start();
            ClientLifecycleEvents.CLIENT_STOPPING.register(mc -> {
                ModConfigAdapter.suspend();   // never let a job's temporary values be saved to disk
                bridge.stop();
            });
            LOG.info("BlockPilot bridge listening on 127.0.0.1:{}", bridge.port);
        } catch (Exception e) {
            LOG.error("BlockPilot bridge failed to start", e);
        }
    }

    private void onTick(Minecraft mc) {
        if (!appliedFocusOption && config.disablePauseOnLostFocus) {
            // In-memory only; lets the agent keep working while the window is in the background.
            mc.options.pauseOnLostFocus = false;
            appliedFocusOption = true;
        }
        boolean toggle = false;
        while (PAUSE_KEY.consumeClick()) toggle = !toggle;
        if (toggle) setPaused(mc, !paused);

        Safety.INSTANCE.tick(mc);
        PrinterScope.tick(mc);
        if (!paused) CONTROL.tick(mc);
    }

    static String pauseKeyName() {
        return PAUSE_KEY.getTranslatedKeyMessage().getString();
    }

    public static void setPaused(Minecraft mc, boolean value) {
        paused = value;
        if (value) {
            CONTROL.cancel(mc, "paused by user (" + pauseKeyName() + ")");
            PrinterAdapter.stopQuietly();
            // hand back normal movement: the user's own fly settings, and walk if already on the ground
            ModConfigAdapter.suspend();
            if (mc.player != null && mc.player.onGround() && mc.player.getAbilities().flying) {
                mc.player.getAbilities().flying = false;
                mc.player.onUpdateAbilities();
            }
        } else {
            ModConfigAdapter.resume();
        }
        if (mc.player != null) {
            mc.player.sendOverlayMessage(Component.literal(value
                ? "§c[BlockPilot] 已暂停 — 再按 " + pauseKeyName() + " 恢复"
                : "§a[BlockPilot] 已恢复"));
        }
        CHAT.add("bridge", value ? "paused" : "resumed");
    }
}

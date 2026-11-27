package dev.blockpilot.bridge;

import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.screens.inventory.AbstractContainerScreen;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.network.protocol.game.ServerboundPlayerInputPacket;
import net.minecraft.world.InteractionHand;
import net.minecraft.world.InteractionResult;
import net.minecraft.world.entity.player.Input;
import net.minecraft.world.inventory.ContainerInput;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.Vec3;

/** Single-shot actions that complete within one client tick. */
final class Actions {
    private Actions() {}

    /**
     * Read, or with "value" set, the client's render distance and tell the server, which sends chunks within the
     * smaller of its view distance and this. Dropping it and raising it again makes the server send the dropped
     * chunks afresh: client-side ghost blocks there are gone. The options file is not written.
     */
    static JsonElement renderDistance(JsonObject p) {
        var opts = Minecraft.getInstance().options;
        JsonObject o = new JsonObject();
        o.addProperty("before", opts.renderDistance().get());
        if (p.has("value")) {
            int v = Json.reqInt(p, "value");
            if (v < 2 || v > 32) throw new RpcException("BAD_PARAMS", "render distance must be 2-32");
            opts.renderDistance().set(v);
            opts.broadcastOptions();
        }
        o.addProperty("value", opts.renderDistance().get());
        o.addProperty("effective", opts.getEffectiveRenderDistance());
        return o;
    }

    static JsonElement selectSlot(JsonObject p) {
        int slot = Json.reqInt(p, "slot");
        if (slot < 0 || slot > 8) throw new RpcException("BAD_PARAMS", "hotbar slot must be 0-8");
        Observe.requirePlayer().getInventory().setSelectedSlot(slot);
        return Observe.stackJson(Observe.requirePlayer().getInventory().getSelectedItem());
    }

    /**
     * The inventory slot (0-35) whose item mines the block at x,y,z fastest while still dropping it
     * (if the block needs a specific tool). slot -1 = empty hand is best.
     */
    static JsonElement bestTool(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        LocalPlayer pl = Observe.requirePlayer();
        var state = mc.level.getBlockState(Json.reqPos(p));
        int best = bestToolSlot(pl, state);
        JsonObject o = new JsonObject();
        o.addProperty("block", Observe.stateString(state));
        o.addProperty("slot", best);
        o.addProperty("item", best < 0 ? null : Json.itemId(pl.getInventory().getItem(best).getItem()));
        o.addProperty("speed", best < 0 ? 1.0f : pl.getInventory().getItem(best).getDestroySpeed(state));
        o.addProperty("drops", !wouldLose(pl, state) && (!state.requiresCorrectToolForDrops()
            || (best >= 0 && pl.getInventory().getItem(best).isCorrectToolForDrops(state))));
        o.addProperty("silk_touch_needed", silkOnly(state));
        return o;
    }

    /**
     * Blocks that drop nothing or something else unless mined with silk touch (requiresCorrectToolForDrops
     * is false for them, so any tool looked fine: a dismantle turned sea lanterns into prismarine crystals).
     * Never broken without silk touch.
     */
    static final String[] SILK_ONLY = {"glass", "sea_lantern", "glowstone", "ice", "ender_chest", "bookshelf",
        "turtle_egg", "coral", "amethyst_cluster", "amethyst_bud", "sculk", "beehive", "bee_nest"};
    /** Blocks that turn into a lesser drop without it (stone to cobblestone...): silk touch preferred if carried. */
    static final String[] SILK_PREFERRED = {"stone", "deepslate", "_ore", "grass_block", "mycelium", "podzol", "clay",
        "melon", "leaves", "cobweb", "mushroom", "snow", "campfire"};

    static boolean idMatches(net.minecraft.world.level.block.state.BlockState state, String[] parts) {
        String id = net.minecraft.core.registries.BuiltInRegistries.BLOCK.getKey(state.getBlock()).getPath();
        for (String part : parts) if (id.contains(part)) return true;
        return false;
    }

    static boolean silkOnly(net.minecraft.world.level.block.state.BlockState state) {
        return idMatches(state, SILK_ONLY) && !state.getBlock().getDescriptionId().endsWith("tinted_glass");
    }

    static boolean hasSilk(net.minecraft.world.item.ItemStack stack) {
        for (var e : stack.getEnchantments().keySet())
            if (e.is(net.minecraft.world.item.enchantment.Enchantments.SILK_TOUCH)) return true;
        return false;
    }

    /** Inventory slot (0-35) that mines `state` fastest while still dropping it (with silk touch where that
     *  keeps the block); -1 = empty hand is best. */
    static int bestToolSlot(LocalPlayer pl, net.minecraft.world.level.block.state.BlockState state) {
        boolean needsTool = state.requiresCorrectToolForDrops();
        boolean wantSilk = silkOnly(state) || idMatches(state, SILK_PREFERRED);
        int best = -1;
        float bestSpeed = 1.0f;
        boolean bestDrops = !needsTool, bestSilk = false;
        for (int i = 0; i < 36; i++) {
            var s = pl.getInventory().getItem(i);
            if (s.isEmpty()) continue;
            boolean drops = !needsTool || s.isCorrectToolForDrops(state);
            boolean silk = wantSilk && hasSilk(s);
            float speed = s.getDestroySpeed(state);
            if ((drops && !bestDrops) || (drops == bestDrops && silk && !bestSilk)
                    || (drops == bestDrops && silk == bestSilk && speed > bestSpeed)) {
                best = i;
                bestSpeed = speed;
                bestDrops = drops;
                bestSilk = silk;
            }
        }
        return best;
    }

    /** True if breaking `state` with the best tool carried would lose the block (silk touch needed, none carried). */
    static boolean wouldLose(LocalPlayer pl, net.minecraft.world.level.block.state.BlockState state) {
        if (!silkOnly(state)) return false;
        int slot = bestToolSlot(pl, state);
        return slot < 0 || !hasSilk(pl.getInventory().getItem(slot));
    }

    /** Swap an inventory slot (0-35) with a hotbar slot (0-8) without opening a screen. */
    static JsonElement inventorySwap(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        LocalPlayer pl = Observe.requirePlayer();
        int slot = Json.reqInt(p, "slot"), hotbar = Json.reqInt(p, "hotbar");
        if (slot < 0 || slot > 35 || hotbar < 0 || hotbar > 8) throw new RpcException("BAD_PARAMS", "slot 0-35, hotbar 0-8");
        if (mc.gui.screen() instanceof AbstractContainerScreen<?>) throw new RpcException("CONTAINER_OPEN", "close the open container first");
        if (slot == hotbar) return ack();
        // Inventory menu: main slots 9-35 keep their index, hotbar 0-8 is menu 36-44.
        int menuSlot = slot < 9 ? 36 + slot : slot;
        mc.gameMode.handleContainerInput(pl.inventoryMenu.containerId, menuSlot, hotbar, ContainerInput.SWAP, pl);
        return ack();
    }

    /** Gather every stack of the item in an inventory slot (0-35) into that slot, up to a full stack (the empty
     *  buckets left one per slot after pouring): pick it up, double-click to collect the rest, put it back. */
    static JsonElement inventoryGather(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        LocalPlayer pl = Observe.requirePlayer();
        int slot = Json.reqInt(p, "slot");
        if (slot < 0 || slot > 35) throw new RpcException("BAD_PARAMS", "slot 0-35");
        if (mc.gui.screen() instanceof AbstractContainerScreen<?>) throw new RpcException("CONTAINER_OPEN", "close the open container first");
        if (pl.getInventory().getItem(slot).isEmpty()) throw new RpcException("EMPTY_SLOT", "slot " + slot + " is empty");
        if (!pl.inventoryMenu.getCarried().isEmpty()) throw new RpcException("CURSOR_BUSY", "something is held on the cursor");
        int menuSlot = slot < 9 ? 36 + slot : slot;
        int id = pl.inventoryMenu.containerId;
        mc.gameMode.handleContainerInput(id, menuSlot, 0, ContainerInput.PICKUP, pl);
        mc.gameMode.handleContainerInput(id, menuSlot, 0, ContainerInput.PICKUP_ALL, pl);
        mc.gameMode.handleContainerInput(id, menuSlot, 0, ContainerInput.PICKUP, pl);
        JsonObject o = new JsonObject();
        o.addProperty("count", pl.getInventory().getItem(slot).getCount());
        return o;
    }

    static JsonElement sendCommand(JsonObject p) {
        String cmd = Json.reqString(p, "command").trim();
        if (cmd.startsWith("/")) cmd = cmd.substring(1);
        Minecraft.getInstance().getConnection().sendCommand(cmd);
        BlockPilotMod.CHAT.add("sent", "/" + cmd);
        return ack();
    }

    static JsonElement sendChat(JsonObject p) {
        if (!BlockPilotMod.config.allowChat) throw new RpcException("CHAT_DISABLED", "allowChat is false in blockpilot-bridge.json");
        String text = Json.reqString(p, "text");
        Minecraft.getInstance().getConnection().sendChat(text);
        BlockPilotMod.CHAT.add("sent", text);
        return ack();
    }

    static JsonElement containerClick(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        if (!(mc.gui.screen() instanceof AbstractContainerScreen<?> cs)) throw new RpcException("NO_CONTAINER", "no container screen open");
        int slot = Json.reqInt(p, "slot");
        int button = Json.optInt(p, "button", 0);
        ContainerInput mode;
        try {
            mode = ContainerInput.valueOf(Json.optString(p, "mode", "PICKUP").toUpperCase());
        } catch (IllegalArgumentException e) {
            throw new RpcException("BAD_PARAMS", "mode must be one of PICKUP, QUICK_MOVE, SWAP, THROW, PICKUP_ALL, CLONE");
        }
        if (slot != -999 && (slot < 0 || slot >= cs.getMenu().slots.size())) throw new RpcException("BAD_PARAMS", "slot out of range");
        mc.gameMode.handleContainerInput(cs.getMenu().containerId, slot, button, mode, mc.player);
        return ack();
    }

    static JsonElement containerClose() {
        LocalPlayer p = Observe.requirePlayer();
        if (Minecraft.getInstance().gui.screen() instanceof AbstractContainerScreen<?>) p.closeContainer();
        return ack();
    }

    static JsonElement setFlying(JsonObject p) {
        LocalPlayer pl = Observe.requirePlayer();
        boolean want = Json.optBool(p, "flying", true);
        if (want && !pl.getAbilities().mayfly) throw new RpcException("CANNOT_FLY", "flight not enabled; run the server's fly command first");
        if (pl.getAbilities().flying != want) {
            pl.getAbilities().flying = want;
            pl.onUpdateAbilities();
        }
        return ack();
    }

    static JsonElement look(JsonObject p) {
        LocalPlayer pl = Observe.requirePlayer();
        if (p.has("x")) {
            face(pl, new Vec3(Json.reqDouble(p, "x"), Json.reqDouble(p, "y"), Json.reqDouble(p, "z")));
        } else {
            pl.setYRot((float) Json.reqDouble(p, "yaw"));
            pl.setXRot((float) Math.max(-90, Math.min(90, Json.reqDouble(p, "pitch"))));
        }
        return ack();
    }

    static JsonElement useBlock(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        LocalPlayer pl = Observe.requirePlayer();
        BlockPos pos = Json.reqPos(p);
        Direction face = Direction.byName(Json.optString(p, "face", "up"));
        if (face == null) throw new RpcException("BAD_PARAMS", "face must be up/down/north/south/east/west");
        Vec3 hit = Vec3.atCenterOf(pos).add(face.getStepX() * 0.5, face.getStepY() * 0.5, face.getStepZ() * 0.5);
        if (pl.getEyePosition().distanceTo(hit) > 4.5) throw new RpcException("OUT_OF_REACH", "target is more than 4.5 blocks away");
        face(pl, hit);
        InteractionResult r = mc.gameMode.useItemOn(pl, InteractionHand.MAIN_HAND, new BlockHitResult(hit, face, pos, false));
        pl.swing(InteractionHand.MAIN_HAND);
        JsonObject o = ack();
        o.addProperty("result", r.toString());
        return o;
    }

    /** Blocks that do something on right-click: never clicked to place against (it would tune, toggle or open). */
    private static final String[] INTERACTIVE = {"note_block", "repeater", "comparator", "lever", "button", "door",
        "trapdoor", "fence_gate", "composter", "daylight_detector", "bell", "crafting_table", "cake", "redstone_wire",
        "anvil", "bed", "respawn_anchor", "lectern", "jukebox", "loom", "grindstone", "smithing", "cartography",
        "stonecutter", "enchanting", "beacon", "brewing", "cauldron", "flower_pot", "crafter"};

    /**
     * Place a block with an exact facing. The printer turns the head itself and, from right above, sometimes gets
     * a horizontal facing wrong or gives up. Here the rotation that
     * gives the facing is sent to the server first, then a neighbouring solid face is clicked, so the facing does
     * not depend on where the player is. look: the direction to look (an observer faces where the player looks,
     * a dropper or piston back toward the player; the caller knows which).
     */
    static JsonElement placeFacing(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        LocalPlayer pl = Observe.requirePlayer();
        BlockPos pos = Json.reqPos(p);
        Direction look = Direction.byName(Json.reqString(p, "look"));
        if (look == null) throw new RpcException("BAD_PARAMS", "look must be up/down/north/south/east/west");
        if (mc.gui.screen() instanceof AbstractContainerScreen<?>) throw new RpcException("CONTAINER_OPEN", "close the open container first");
        if (!mc.level.getBlockState(pos).canBeReplaced()) throw new RpcException("OCCUPIED", "something stands at " + pos.toShortString());
        holdItem(mc, pl, Json.reqString(p, "item"));

        Vec3 eye = pl.getEyePosition();
        BlockPos against = null;
        Direction face = null;
        Vec3 hit = null;
        // a plain block first; else one that does something on right-click (a hopper, a dropper), clicked while
        // sneaking so it places instead
        boolean sneak = false;
        for (int pass = 0; pass < 2 && against == null; pass++) {
            for (Direction d : Direction.values()) {
                BlockPos n = pos.relative(d);
                var ns = mc.level.getBlockState(n);
                if (ns.isAir() || ns.canBeReplaced()) continue;
                boolean acts = mc.level.getBlockEntity(n) != null || idMatches(ns, INTERACTIVE);
                if (acts != (pass == 1)) continue;
                Direction f = d.getOpposite();
                Vec3 h = Vec3.atCenterOf(n).add(f.getStepX() * 0.5, f.getStepY() * 0.5, f.getStepZ() * 0.5);
                if (eye.distanceTo(h) > 4.5 || (hit != null && eye.distanceTo(h) >= eye.distanceTo(hit))) continue;
                against = n;
                face = f;
                hit = h;
                sneak = pass == 1;
            }
        }
        if (against == null) throw new RpcException("NO_FACE", "no block in reach beside " + pos.toShortString() + " to place against");

        float yaw = switch (look) {
            case NORTH -> 180f;
            case SOUTH -> 0f;
            case WEST -> 90f;
            case EAST -> -90f;
            default -> pl.getYRot();
        };
        float pitch = look == Direction.UP ? -90f : look == Direction.DOWN ? 90f : 0f;
        pl.setYRot(yaw);
        pl.setXRot(pitch);
        sendRotation(mc, pl, yaw, pitch);
        Input keys = pl.input.keyPresses;
        InteractionResult r;
        try {
            if (sneak) setShift(mc, pl, new Input(keys.forward(), keys.backward(), keys.left(), keys.right(), keys.jump(), true, keys.sprint()));
            r = mc.gameMode.useItemOn(pl, InteractionHand.MAIN_HAND, new BlockHitResult(hit, face, against, false));
        } finally {
            if (sneak) setShift(mc, pl, keys);
        }
        pl.swing(InteractionHand.MAIN_HAND);
        JsonObject o = ack();
        o.addProperty("result", r.toString());
        o.addProperty("sneaked", sneak);
        o.addProperty("block", Observe.stateString(mc.level.getBlockState(pos)));
        return o;
    }

    /**
     * Shift held or let go right now, on both sides: the client checks it before using the block it clicks, the
     * server when the click arrives (the input packet goes first). Letting go puts back what the client last sent,
     * so the server agrees with the client's own input again.
     */
    private static void setShift(Minecraft mc, LocalPlayer pl, Input keys) {
        pl.input.keyPresses = keys;
        mc.getConnection().send(new ServerboundPlayerInputPacket(keys.shift() ? keys : pl.getLastSentInput()));
    }

    /**
     * Tell the server where the player looks. Litematica Printer rewrites the rotation of every outgoing move packet
     * with the last look it queued for itself, so go through its own method that sends a look past that override when the printer is installed.
     */
    private static void sendRotation(Minecraft mc, LocalPlayer pl, float yaw, float pitch) {
        try {
            Class.forName("me.aleksilassila.litematica.printer.utils.minecraft.NetworkUtils")
                .getMethod("sendLookPacketIgnoringQueuedLook", LocalPlayer.class, float.class, float.class)
                .invoke(null, pl, yaw, pitch);
            return;
        } catch (ReflectiveOperationException | LinkageError e) {
            // no printer (or a version without that method): nothing rewrites our packet
        }
        mc.getConnection().send(new net.minecraft.network.protocol.game.ServerboundMovePlayerPacket.Rot(
            yaw, pitch, pl.onGround(), pl.horizontalCollision));
    }

    /** Put the item in the main hand: select it in the hotbar, swap it into the selected slot, or (creative) make one. */
    private static void holdItem(Minecraft mc, LocalPlayer pl, String id) {
        var inv = pl.getInventory();
        int found = -1;
        for (int i = 0; i < 36 && found < 0; i++) if (Json.itemId(inv.getItem(i).getItem()).equals(id)) found = i;
        int sel = inv.getSelectedSlot();
        if (found < 0) {
            if (!pl.getAbilities().instabuild) throw new RpcException("NO_ITEM", id + " is not in the inventory");
            var item = net.minecraft.core.registries.BuiltInRegistries.ITEM.getValue(net.minecraft.resources.Identifier.parse(id));
            mc.gameMode.handleCreativeModeItemAdd(new net.minecraft.world.item.ItemStack(item), 36 + sel);
            inv.setItem(sel, new net.minecraft.world.item.ItemStack(item));
        } else if (found < 9) {
            inv.setSelectedSlot(found);
        } else {
            mc.gameMode.handleContainerInput(pl.inventoryMenu.containerId, found, sel, ContainerInput.SWAP, pl);
        }
    }

    static void face(LocalPlayer pl, Vec3 target) {
        Vec3 d = target.subtract(pl.getEyePosition());
        double horiz = Math.sqrt(d.x * d.x + d.z * d.z);
        pl.setYRot((float) Math.toDegrees(Math.atan2(-d.x, d.z)));
        pl.setXRot((float) Math.toDegrees(-Math.atan2(d.y, horiz)));
    }

    /** Turns toward target by at most maxStep degrees per axis; returns the remaining angle in degrees. */
    static float turnToward(LocalPlayer pl, Vec3 target, float maxStep) {
        Vec3 d = target.subtract(pl.getEyePosition());
        double horiz = Math.sqrt(d.x * d.x + d.z * d.z);
        float yaw = (float) Math.toDegrees(Math.atan2(-d.x, d.z));
        float pitch = (float) Math.toDegrees(-Math.atan2(d.y, horiz));
        float dy = net.minecraft.util.Mth.wrapDegrees(yaw - pl.getYRot());
        float dp = pitch - pl.getXRot();
        pl.setYRot(pl.getYRot() + net.minecraft.util.Mth.clamp(dy, -maxStep, maxStep));
        pl.setXRot(pl.getXRot() + net.minecraft.util.Mth.clamp(dp, -maxStep, maxStep));
        return Math.max(Math.abs(dy), Math.abs(dp)) - maxStep;
    }

    static JsonObject ack() {
        JsonObject o = new JsonObject();
        o.addProperty("done", true);
        return o;
    }
}

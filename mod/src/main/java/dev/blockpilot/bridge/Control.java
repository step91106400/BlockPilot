package dev.blockpilot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import net.minecraft.client.KeyMapping;
import net.minecraft.client.Minecraft;
import net.minecraft.client.Options;
import net.minecraft.client.gui.screens.inventory.AbstractContainerScreen;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.world.InteractionHand;
import net.minecraft.world.inventory.ContainerInput;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.phys.Vec3;

import java.util.EnumSet;
import java.util.HashSet;
import java.util.Set;

/**
 * Runs at most one tick-based task (movement, key holds, block breaking, menu opening).
 * Starting a new task cancels the previous one. Keys are re-asserted every tick, so it keeps
 * working while the window is unfocused; only keys this class pressed are ever released.
 */
final class Control {
    enum Key { FORWARD, BACK, LEFT, RIGHT, JUMP, SNEAK, SPRINT, ATTACK, USE }

    interface Task {
        String kind();
        /** Advance one tick; return the keys to hold. Call {@link Ctx#finish}/{@link Ctx#fail} to end. */
        Set<Key> tick(Minecraft mc, LocalPlayer p, Ctx ctx);
        default JsonObject progress() { return new JsonObject(); }
    }

    static final class Ctx {
        int ticks;
        String state = "running";
        String message = "";
        void finish(String msg) { state = "done"; message = msg; }
        void fail(String code, String msg) { state = "failed"; message = code + ": " + msg; }
    }

    private Task task;
    private Ctx ctx;
    private int taskSeq = 0;
    private final Set<KeyMapping> pressed = new HashSet<>();

    JsonElement start(Task t) {
        Minecraft mc = Minecraft.getInstance();
        if (task != null && "running".equals(ctx.state)) {
            ctx.state = "cancelled";
            ctx.message = "replaced by " + t.kind();
        }
        releaseAll(mc);
        task = t;
        ctx = new Ctx();
        taskSeq++;
        return status();
    }

    void cancel(Minecraft mc, String why) {
        if (task != null && "running".equals(ctx.state)) {
            ctx.state = "cancelled";
            ctx.message = why;
        }
        releaseAll(mc);
    }

    JsonObject status() {
        JsonObject o = new JsonObject();
        if (task == null) {
            o.addProperty("state", "idle");
            return o;
        }
        o.addProperty("id", taskSeq);
        o.addProperty("kind", task.kind());
        o.addProperty("state", ctx.state);
        o.addProperty("message", ctx.message);
        o.addProperty("ticks", ctx.ticks);
        o.add("progress", task.progress());
        return o;
    }

    void tick(Minecraft mc) {
        if (task == null || !"running".equals(ctx.state)) return;
        LocalPlayer p = mc.player;
        if (p == null) {
            ctx.fail("NOT_IN_WORLD", "player left the world");
            releaseAll(mc);
            return;
        }
        Set<Key> keys;
        try {
            keys = task.tick(mc, p, ctx);
        } catch (RuntimeException e) {
            ctx.fail("ERROR", e.toString());
            keys = Set.of();
        }
        ctx.ticks++;
        if (!"running".equals(ctx.state)) keys = Set.of();
        apply(mc.options, keys);
    }

    private void apply(Options o, Set<Key> keys) {
        Set<KeyMapping> want = new HashSet<>();
        for (Key k : keys) want.add(mapping(o, k));
        for (KeyMapping km : pressed) if (!want.contains(km)) km.setDown(false);
        for (KeyMapping km : want) km.setDown(true);
        pressed.clear();
        pressed.addAll(want);
    }

    private void releaseAll(Minecraft mc) {
        for (KeyMapping km : pressed) km.setDown(false);
        pressed.clear();
    }

    private static KeyMapping mapping(Options o, Key k) {
        return switch (k) {
            case FORWARD -> o.keyUp;
            case BACK -> o.keyDown;
            case LEFT -> o.keyLeft;
            case RIGHT -> o.keyRight;
            case JUMP -> o.keyJump;
            case SNEAK -> o.keyShift;
            case SPRINT -> o.keySprint;
            case ATTACK -> o.keyAttack;
            case USE -> o.keyUse;
        };
    }

    // ---------------------------------------------------------------- tasks

    boolean isRunning() {
        return task != null && "running".equals(ctx.state);
    }

    static Task gotoTask(JsonObject p) {
        Vec3 target = new Vec3(Json.reqDouble(p, "x"), Json.reqDouble(p, "y"), Json.reqDouble(p, "z"));
        double tol = Json.optDouble(p, "tolerance", 0.8);
        boolean fly = Json.optBool(p, "fly", true);
        int maxTicks = Json.optInt(p, "max_ticks", -1);
        GotoTask t = new GotoTask(target, tol, fly, maxTicks);
        t.mode = Json.optString(p, "mode", "auto");
        if (!t.mode.equals("auto") && !t.mode.equals("strafe") && !t.mode.equals("direct"))
            throw new RpcException("BAD_PARAMS", "mode must be auto, strafe or direct");
        return t;
    }

    static Task gotoTask(Vec3 target, double tol, int maxTicks) {
        return new GotoTask(target, tol, true, maxTicks);
    }

    /**
     * Fly through a list of waypoints without stopping at the intermediate ones (only the last is a real
     * arrival), optionally capped at max_speed blocks/s. Lets the printer work while we keep moving.
     * A point [x, y, z, speed] caps the leg that ends there at its own speed instead (fast over stretches with
     * nothing to print, slow where the printer is busy).
     */
    static Task pathTask(JsonObject p) {
        java.util.List<Vec3> pts = new java.util.ArrayList<>();
        java.util.List<Double> speeds = new java.util.ArrayList<>();
        double maxSpeed = Json.optDouble(p, "max_speed", -1);
        for (JsonElement e : p.getAsJsonArray("points")) {
            JsonArray a = e.getAsJsonArray();
            pts.add(new Vec3(a.get(0).getAsDouble(), a.get(1).getAsDouble(), a.get(2).getAsDouble()));
            speeds.add(a.size() > 3 ? a.get(3).getAsDouble() : maxSpeed);
        }
        if (pts.isEmpty()) throw new RpcException("BAD_PARAMS", "points is empty");
        double tol = Json.optDouble(p, "tolerance", 0.8);
        double passTol = Json.optDouble(p, "pass_tolerance", 1.0);
        return new Task() {
            int idx = 0;
            GotoTask leg;
            Ctx legCtx;
            public String kind() { return "path"; }

            public JsonObject progress() {
                JsonObject o = new JsonObject();
                o.addProperty("point", idx);
                o.addProperty("total", pts.size());
                o.addProperty("max_speed", speeds.get(Math.min(idx, speeds.size() - 1)));
                return o;
            }

            public Set<Key> tick(Minecraft mc, LocalPlayer pl, Ctx ctx) {
                while (true) {
                    if (leg == null) {
                        boolean last = idx == pts.size() - 1;
                        leg = new GotoTask(pts.get(idx), last ? tol : passTol, true, -1);
                        leg.passThrough = !last;
                        leg.maxSpeed = speeds.get(idx);
                        legCtx = new Ctx();
                    }
                    Set<Key> keys = leg.tick(mc, pl, legCtx);
                    legCtx.ticks++;
                    if ("running".equals(legCtx.state)) return keys;
                    if ("failed".equals(legCtx.state)) {
                        ctx.fail(legCtx.message.split(":", 2)[0], "waypoint " + idx + ": " + legCtx.message);
                        return keys;
                    }
                    leg = null;
                    if (++idx >= pts.size()) {
                        ctx.finish("arrived");
                        return keys;
                    }
                }
            }
        };
    }

    /**
     * Eat the item in the given hotbar slot: look straight up and sneak so the right-click cannot hit a
     * block (no chests, levers or Litematica tool actions), hold "use" until the stack shrinks, then
     * restore the previously selected slot.
     */
    static Task eatTask(int hotbarSlot) {
        return new Task() {
            int previous = -1;
            int startCount;
            net.minecraft.world.item.Item item;
            public String kind() { return "eat"; }
            public Set<Key> tick(Minecraft mc, LocalPlayer pl, Ctx ctx) {
                var inv = pl.getInventory();
                if (ctx.ticks == 0) {
                    previous = inv.getSelectedSlot();
                    inv.setSelectedSlot(hotbarSlot);
                    item = inv.getItem(hotbarSlot).getItem();
                    startCount = inv.getItem(hotbarSlot).getCount();
                }
                var stack = inv.getItem(hotbarSlot);
                boolean consumed = stack.getItem() != item || stack.getCount() < startCount;
                if (consumed || ctx.ticks > 80) {
                    inv.setSelectedSlot(previous);
                    if (consumed) ctx.finish("ate " + Json.itemId(item));
                    else ctx.fail("EAT_FAILED", "could not eat " + Json.itemId(item));
                    return Set.of();
                }
                pl.setXRot(-90f);
                Set<Key> keys = EnumSet.of(Key.USE, Key.SNEAK);
                if (pl.getAbilities().flying) keys.add(Key.JUMP);   // cancel the sneak descent
                return keys;
            }
        };
    }

    static final double DIRECT_MIN = 12;     // auto mode: fly direct when farther than this horizontally
    static final double DIRECT_EXIT = 6;     // ...and strafe the last blocks
    static final float DIRECT_TURN = 20;     // degrees per tick

    private static final class GotoTask implements Task {
        final Vec3 target;
        final double tol;
        final boolean fly;
        int maxTicks;
        boolean passThrough;        // intermediate waypoint: done on entering tol, no braking, no settling
        double maxSpeed = -1;       // horizontal cap in blocks/s (coast when faster)
        // "strafe": keep the facing, combine W/A/S/D; "direct": turn to face the target and sprint;
        // "auto": direct for long flights (not for path waypoints), strafe for short hops and the final approach.
        String mode = "strafe";
        Boolean direct = null;      // decided on the first tick, then latched off near the target
        double best = Double.MAX_VALUE;
        int lastImprovement = 0;
        int unstickTicks = 0;
        int unstickAttempts = 0;
        int settle = 0;
        double lastDist = -1;

        GotoTask(Vec3 target, double tol, boolean fly, int maxTicks) {
            this.target = target;
            this.tol = tol;
            this.fly = fly;
            this.maxTicks = maxTicks;
        }

        public String kind() { return "goto"; }

        public JsonObject progress() {
            JsonObject o = new JsonObject();
            o.add("target", Json.vec(target));
            o.addProperty("remaining", Math.round(lastDist * 10) / 10.0);
            o.addProperty("mode", Boolean.TRUE.equals(direct) ? "direct" : "strafe");
            return o;
        }

        public Set<Key> tick(Minecraft mc, LocalPlayer p, Ctx ctx) {
            Set<Key> keys = EnumSet.noneOf(Key.class);
            if (fly && !p.getAbilities().flying) {
                if (!p.getAbilities().mayfly) {
                    ctx.fail("CANNOT_FLY", "flight not enabled; run the server's fly command first");
                    return keys;
                }
                p.getAbilities().flying = true;
                p.onUpdateAbilities();
            }
            Vec3 pos = p.position();
            double dx = target.x - pos.x, dy = target.y - pos.y, dz = target.z - pos.z;
            double horiz = Math.sqrt(dx * dx + dz * dz);
            double dist = Math.sqrt(horiz * horiz + dy * dy);
            lastDist = dist;
            if (maxTicks < 0) maxTicks = (int) (200 + dist * 8);

            if (horiz <= tol && Math.abs(dy) <= tol) {
                if (passThrough || ++settle >= 4) ctx.finish("arrived");
                return keys;
            }
            settle = 0;
            if (ctx.ticks > maxTicks) {
                ctx.fail("TIMEOUT", "did not arrive within " + maxTicks + " ticks, " + Math.round(dist) + " blocks left");
                return keys;
            }
            if (dist < best - 0.3) {
                best = dist;
                lastImprovement = ctx.ticks;
            } else if (ctx.ticks - lastImprovement > 60 && unstickTicks == 0) {
                if (++unstickAttempts > 3) {
                    ctx.fail("STUCK", "no progress for 3s near " + p.blockPosition().toShortString());
                    return keys;
                }
                unstickTicks = 12;
                lastImprovement = ctx.ticks;
            }
            if (unstickTicks > 0) {
                unstickTicks--;
                keys.add(Key.JUMP);
                if (!fly) keys.add(Key.FORWARD);
                return keys;
            }

            Vec3 v = p.getDeltaMovement();
            if (direct == null)
                direct = fly && !passThrough && (mode.equals("direct") || (mode.equals("auto") && horiz > DIRECT_MIN));
            if (direct && horiz < DIRECT_EXIT) direct = false;     // the last blocks: precise strafing
            if (horiz > tol) {
                double along = (v.x * dx + v.z * dz) / Math.max(horiz, 1e-6);
                double stopping = fly && !passThrough ? Math.max(0, along) * 10 : 0;
                boolean tooFast = maxSpeed > 0 && Math.sqrt(v.x * v.x + v.z * v.z) * 20 > maxSpeed;
                if (direct) {
                    // Face the target (yaw only, smoothly) and fly forward; sprint once lined up and far
                    // from the braking point. Twice the speed of strafing, and a straight line.
                    float wantYaw = (float) Math.toDegrees(Math.atan2(-dx, dz));
                    float err = net.minecraft.util.Mth.wrapDegrees(wantYaw - p.getYRot());
                    p.setYRot(p.getYRot() + net.minecraft.util.Mth.clamp(err, -DIRECT_TURN, DIRECT_TURN));
                    float left = Math.abs(err) - DIRECT_TURN;
                    if (left < 45 && horiz - stopping > tol * 0.5 && !tooFast) {
                        keys.add(Key.FORWARD);
                        if (left < 15 && horiz - stopping > DIRECT_EXIT) keys.add(Key.SPRINT);
                    }
                } else if (horiz - stopping > tol * 0.5 && !tooFast) {
                    // Strafe: keep the current facing and combine W/A/S/D (8 directions, re-aimed every
                    // tick) instead of turning towards the target. Faster for short hops and does not
                    // fight the printer's own rotations.
                    double yaw = Math.toRadians(p.getYRot());
                    double ux = dx / horiz, uz = dz / horiz;
                    double fwd = -Math.sin(yaw) * ux + Math.cos(yaw) * uz;
                    double right = -Math.cos(yaw) * ux - Math.sin(yaw) * uz;
                    if (fwd > 0.38) keys.add(Key.FORWARD);
                    else if (fwd < -0.38) keys.add(Key.BACK);
                    if (right > 0.38) keys.add(Key.RIGHT);
                    else if (right < -0.38) keys.add(Key.LEFT);
                }
                if (!fly && p.horizontalCollision && p.onGround()) keys.add(Key.JUMP);
            }
            if (fly) {
                double stopV = Math.abs(v.y) * 1.6;
                if (dy > Math.max(tol * 0.5, v.y > 0 ? stopV : 0)) keys.add(Key.JUMP);
                else if (dy < -Math.max(tol * 0.5, v.y < 0 ? stopV : 0)) keys.add(Key.SNEAK);
            }
            return keys;
        }
    }

    /**
     * Break a list of blocks one after another without a round trip per block. For each position the best
     * tool in the inventory is selected (swapped into the selected hotbar slot if needed). Positions that
     * are already air are skipped, out-of-reach ones are reported. With fly_before_last, flight is turned
     * back on before the last block (the one we stand on) is broken.
     */
    static Task breakListTask(JsonObject p) {
        java.util.List<BlockPos> list = new java.util.ArrayList<>();
        for (JsonElement e : p.getAsJsonArray("positions")) {
            JsonArray a = e.getAsJsonArray();
            list.add(new BlockPos(a.get(0).getAsInt(), a.get(1).getAsInt(), a.get(2).getAsInt()));
        }
        boolean flyBeforeLast = Json.optBool(p, "fly_before_last", false);
        int perBlockMax = Json.optInt(p, "max_ticks_per_block", 200);
        int gap = Json.optInt(p, "gap_ticks", 0);
        float turnStep = (float) Json.optDouble(p, "turn_deg_per_tick", 30);
        return new Task() {
            int idx = 0, started = -1, broken = 0, cooldownUntil = 0;
            BlockState initial;
            final JsonArray failed = new JsonArray();
            final JsonArray needsSilk = new JsonArray();   // skipped: would be lost without silk touch
            final java.util.Map<net.minecraft.world.level.block.Block, Integer> toolFor = new java.util.HashMap<>();
            public String kind() { return "break_list"; }

            public JsonObject progress() {
                JsonObject o = new JsonObject();
                o.addProperty("done", idx);
                o.addProperty("total", list.size());
                o.addProperty("broken", broken);
                o.add("failed", failed);
                o.add("needs_silk_touch", needsSilk);
                return o;
            }

            void next() { idx++; started = -1; }

            public Set<Key> tick(Minecraft mc, LocalPlayer pl, Ctx ctx) {
                if (ctx.ticks < cooldownUntil) return Set.of();
                while (idx < list.size()) {
                    BlockPos pos = list.get(idx);
                    BlockState now = mc.level.getBlockState(pos);
                    if (started < 0) {
                        if (now.isAir()) { next(); continue; }
                        if (pl.getEyePosition().distanceTo(Vec3.atCenterOf(pos)) > 4.5) { failed.add(Json.pos(pos)); next(); continue; }
                        if (Actions.wouldLose(pl, now)) { needsSilk.add(Json.pos(pos)); next(); continue; }
                        // turn like a player would, and only start digging once aimed
                        if (Actions.turnToward(pl, Vec3.atCenterOf(pos), turnStep) > 2) return Set.of();
                        initial = now;
                        started = ctx.ticks;
                        equip(mc, pl, now);
                        if (flyBeforeLast && idx == list.size() - 1 && !pl.getAbilities().flying && pl.getAbilities().mayfly) {
                            pl.getAbilities().flying = true;
                            pl.onUpdateAbilities();
                        }
                    } else if (now != initial) {
                        broken++;
                        next();
                        cooldownUntil = ctx.ticks + gap;
                        return Set.of();
                    } else if (ctx.ticks - started > perBlockMax) {
                        failed.add(Json.pos(pos));
                        next();
                        cooldownUntil = ctx.ticks + gap;
                        return Set.of();
                    }
                    Vec3 center = Vec3.atCenterOf(pos);
                    Actions.face(pl, center);
                    Vec3 d = pl.getEyePosition().subtract(center);
                    Direction face = Direction.getApproximateNearest(d.x, d.y, d.z);
                    if (ctx.ticks == started) mc.gameMode.startDestroyBlock(pos, face);
                    else mc.gameMode.continueDestroyBlock(pos, face);
                    pl.swing(InteractionHand.MAIN_HAND);
                    return Set.of();
                }
                ctx.finish("broke " + broken + " of " + list.size() + (failed.isEmpty() ? "" : ", failed " + failed.size()));
                return Set.of();
            }

            void equip(Minecraft mc, LocalPlayer pl, BlockState state) {
                int slot = toolFor.computeIfAbsent(state.getBlock(), b -> Actions.bestToolSlot(pl, state));
                if (slot < 0) return;
                var inv = pl.getInventory();
                if (slot < 9) {
                    inv.setSelectedSlot(slot);
                } else if (!(mc.gui.screen() instanceof AbstractContainerScreen<?>)) {
                    // swap the tool into the selected hotbar slot; remember its new home
                    int sel = inv.getSelectedSlot();
                    mc.gameMode.handleContainerInput(pl.inventoryMenu.containerId, slot, sel, ContainerInput.SWAP, pl);
                    toolFor.replaceAll((b, s) -> s == slot ? sel : s == sel ? slot : s);
                }
            }
        };
    }

    static Task holdKeysTask(JsonObject p) {
        Set<Key> keys = EnumSet.noneOf(Key.class);
        JsonArray arr = p.has("keys") ? p.getAsJsonArray("keys") : new JsonArray();
        for (JsonElement e : arr) {
            try {
                keys.add(Key.valueOf(e.getAsString().toUpperCase()));
            } catch (IllegalArgumentException ex) {
                throw new RpcException("BAD_PARAMS", "unknown key " + e.getAsString() + "; use forward/back/left/right/jump/sneak/sprint/attack/use");
            }
        }
        int ticks = Math.max(1, Math.min(200, Json.optInt(p, "ticks", 1)));
        return new Task() {
            public String kind() { return "hold_keys"; }
            public Set<Key> tick(Minecraft mc, LocalPlayer pl, Ctx ctx) {
                if (ctx.ticks >= ticks) {
                    ctx.finish("held " + ticks + " ticks");
                    return Set.of();
                }
                return keys;
            }
        };
    }

    static Task breakTask(JsonObject p) {
        BlockPos pos = Json.reqPos(p);
        int maxTicks = Json.optInt(p, "max_ticks", 300);
        return new Task() {
            BlockState initial;
            public String kind() { return "break_block"; }
            public Set<Key> tick(Minecraft mc, LocalPlayer pl, Ctx ctx) {
                BlockState now = mc.level.getBlockState(pos);
                if (ctx.ticks == 0) {
                    initial = now;
                    if (now.isAir()) {
                        ctx.finish("already air");
                        return Set.of();
                    }
                }
                if (now != initial) {
                    ctx.finish("broken: " + Observe.stateString(initial));
                    return Set.of();
                }
                Vec3 center = Vec3.atCenterOf(pos);
                if (pl.getEyePosition().distanceTo(center) > 4.5) {
                    ctx.fail("OUT_OF_REACH", "block is more than 4.5 blocks away");
                    return Set.of();
                }
                if (ctx.ticks > maxTicks) {
                    ctx.fail("TIMEOUT", "block not broken after " + maxTicks + " ticks");
                    return Set.of();
                }
                Actions.face(pl, center);
                Vec3 d = pl.getEyePosition().subtract(center);
                Direction face = Direction.getApproximateNearest(d.x, d.y, d.z);
                if (ctx.ticks == 0) mc.gameMode.startDestroyBlock(pos, face);
                else mc.gameMode.continueDestroyBlock(pos, face);
                pl.swing(InteractionHand.MAIN_HAND);
                return Set.of();
            }
        };
    }

    /** Sneak + swap-offhand, which many server menu plugins bind to "Shift+F". */
    static Task serverMenuTask() {
        return new Task() {
            public String kind() { return "open_server_menu"; }
            public Set<Key> tick(Minecraft mc, LocalPlayer pl, Ctx ctx) {
                int t = ctx.ticks;
                if (t == 3) {
                    mc.getConnection().send(new ServerboundPlayerActionPacket(
                        ServerboundPlayerActionPacket.Action.SWAP_ITEM_WITH_OFFHAND, BlockPos.ZERO, Direction.DOWN));
                }
                // While flying, sneak alone descends; jump cancels it out and the server still sees sneaking.
                if (t <= 5) return pl.getAbilities().flying ? EnumSet.of(Key.SNEAK, Key.JUMP) : EnumSet.of(Key.SNEAK);
                if (mc.gui.screen() instanceof AbstractContainerScreen<?>) {
                    ctx.finish("menu open: " + mc.gui.screen().getTitle().getString());
                } else if (t > 60) {
                    ctx.fail("MENU_NOT_OPENED", "no container screen appeared within 3s");
                }
                return Set.of();
            }
        };
    }
}

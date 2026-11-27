package dev.blockpilot.bridge;

import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import net.minecraft.client.Minecraft;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.BlockPos;
import net.minecraft.world.entity.LivingEntity;
import net.minecraft.world.entity.monster.Creeper;
import net.minecraft.world.entity.monster.Enemy;
import net.minecraft.world.entity.monster.RangedAttackMob;
import net.minecraft.world.inventory.ContainerInput;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.Vec3;

import java.util.List;

/**
 * Tick-level survival reflexes that run while an agent job is active ("armed" with a lease the runtime
 * keeps renewing). Never runs while the user has paused the agent. While a reflex is active the agent's
 * control RPCs are refused with SAFETY, so the job waits; afterwards it resumes on its own.
 *
 * Priorities: restore lost flight > evade threats (mobs, damage, fire, lava, drowning) > eat.
 * Policy is avoid, never fight.
 */
final class Safety {
    static final Safety INSTANCE = new Safety();

    private static final List<String> FOODS = List.of(
        "minecraft:golden_carrot", "minecraft:cooked_beef", "minecraft:cooked_porkchop", "minecraft:cooked_mutton",
        "minecraft:cooked_salmon", "minecraft:baked_potato", "minecraft:bread", "minecraft:cooked_chicken",
        "minecraft:cooked_cod", "minecraft:carrot", "minecraft:apple");
    private static final List<String> EMERGENCY_FOODS = List.of("minecraft:golden_apple", "minecraft:enchanted_golden_apple");

    private final ControlLease lease = new ControlLease(this::stopAutomation);
    private String active;           // null, "evade", "eat"
    private String reason = "";
    private String lastEvent = "";
    private boolean noFood;
    private int calmTicks;
    private int evadeMoves;
    private float lastHealth = -1;
    private long lastFlyCommand;
    private int foodWarnCooldown;

    boolean isActive() {
        return active != null;
    }

    String describe() {
        return active + ": " + reason;
    }

    JsonElement arm(JsonObject p) {
        boolean armed = Json.optBool(p, "armed", true);
        lease.arm(armed, System.currentTimeMillis(), 1000L * Json.optInt(p, "lease_seconds", 30));
        return status();
    }

    /** Any RPC from the runtime keeps the lease alive. */
    void touch() {
        lease.touch(System.currentTimeMillis());
    }

    boolean hasExpiredLease() {
        return lease.expired();
    }

    boolean leaseActive() {
        return lease.isArmed(System.currentTimeMillis());
    }

    private void stopAutomation() {
        try {
            PrinterAdapter.stop();
        } catch (RpcException e) {
            if (!"NO_PRINTER".equals(e.code)) throw e;  // flying without the optional printer is supported
        } finally {
            // end() cancels ordinary movement too, even when active is null.
            end(Minecraft.getInstance(), lease.expired() ? "runtime control lease expired" : "disarmed");
        }
        ModConfigAdapter.restoreTemporary(new JsonObject());
        if (lease.expired()) event("runtime lease expired; printer and controls stopped");
    }

    JsonObject status() {
        JsonObject o = new JsonObject();
        o.addProperty("armed", lease.isArmed(System.currentTimeMillis()));
        o.addProperty("lease_expired", lease.expired());
        o.addProperty("active", active);
        o.addProperty("reason", reason);
        o.addProperty("last_event", lastEvent);
        o.addProperty("no_food", noFood);
        return o;
    }

    private void event(String msg) {
        lastEvent = msg;
        BlockPilotMod.CHAT.add("safety", msg);
    }

    private void end(Minecraft mc, String why) {
        if (active != null) event(active + " finished: " + why);
        active = null;
        reason = "";
        BlockPilotMod.CONTROL.cancel(mc, "safety reflex ended");
    }

    void tick(Minecraft mc) {
        try {
            lease.check(System.currentTimeMillis());
        } catch (RuntimeException e) {
            // The lease stays expired and stopAutomation has released movement.
            // Retry next tick without letting an optional-mod error crash the client.
            BlockPilotMod.LOG.warn("could not finish stopping expired automation", e);
            return;
        }
        LocalPlayer p = mc.player;
        boolean live = lease.isArmed(System.currentTimeMillis()) && !BlockPilotMod.paused && p != null && mc.level != null;
        if (!live) {
            if (active != null) end(mc, "not armed");
            lastHealth = -1;
            return;
        }
        BridgeConfig cfg = BlockPilotMod.config;
        if (foodWarnCooldown > 0) foodWarnCooldown--;

        // 1. Lost flight while airborne (e.g. after rejoining): restore it before anything else.
        if (!p.getAbilities().flying && !p.onGround() && !p.isInWater() && dropBelow(mc, p) > 2) {
            if (p.getAbilities().mayfly) {
                p.getAbilities().flying = true;
                p.onUpdateAbilities();
                event("flight restored mid-air");
            } else if (System.currentTimeMillis() - lastFlyCommand > 3000) {
                lastFlyCommand = System.currentTimeMillis();
                mc.getConnection().sendCommand(cfg.flyCommand);
                event("falling without flight; sent /" + cfg.flyCommand);
            }
        }

        // 2. Threats.
        float health = p.getHealth();
        boolean hurt = lastHealth >= 0 && health < lastHealth - 0.01f;
        lastHealth = health;
        Threat t = scan(mc, p, hurt, cfg);
        if (t != null) {
            calmTicks = 0;
            if (!"evade".equals(active)) {
                startEvade(mc, p, t);
            } else if (!BlockPilotMod.CONTROL.isRunning() && evadeMoves < 6) {
                startEvade(mc, p, t);   // still threatened after the last move: keep going
            }
            return;
        }
        if ("evade".equals(active)) {
            if (++calmTicks >= 60) end(mc, "no threats for 3s");
            return;
        }

        // 3. Eating.
        if ("eat".equals(active)) {
            if (!BlockPilotMod.CONTROL.isRunning()) end(mc, "done");
            return;
        }
        int food = p.getFoodData().getFoodLevel();
        boolean emergency = health < cfg.safetyLowHealth;
        boolean hungry = food <= cfg.safetyEatBelowFood || (health < p.getMaxHealth() - 6 && food < 20);
        // no longer hungry: the warning is over (it stayed set with food 20 and food in the inventory, and every
        // build stopped at once with NO_FOOD)
        if (!hungry && !emergency) noFood = false;
        if ((hungry || emergency) && mc.gui.screen() == null) {
            int slot = prepareFood(mc, p, emergency, food < 20);
            if (slot < 0) {
                if (!noFood || foodWarnCooldown == 0) event("hungry (" + food + ") but no food in the inventory");
                noFood = true;
                foodWarnCooldown = 1200;
                return;
            }
            noFood = false;
            active = "eat";
            reason = emergency ? "low health " + health : "food " + food;
            PrinterAdapter.stopQuietly();
            BlockPilotMod.CONTROL.start(Control.eatTask(slot));
            event("eating (" + reason + ")");
        }
    }

    private record Threat(String what, Vec3 away) {}

    private Threat scan(Minecraft mc, LocalPlayer p, boolean hurt, BridgeConfig cfg) {
        if (p.isInLava()) return new Threat("in lava", Vec3.ZERO);
        if (p.isOnFire()) return new Threat("on fire", Vec3.ZERO);
        if (p.isUnderWater() && p.getAirSupply() < p.getMaxAirSupply() / 3) return new Threat("drowning", Vec3.ZERO);
        Vec3 pos = p.position();
        double r = Math.max(cfg.safetyRangedRadius, cfg.safetyMeleeRadius);
        List<LivingEntity> mobs = mc.level.getEntitiesOfClass(LivingEntity.class,
            new AABB(pos.x - r, pos.y - r, pos.z - r, pos.x + r, pos.y + r, pos.z + r),
            e -> e instanceof Enemy && e.isAlive());
        LivingEntity worst = null;
        String what = null;
        for (LivingEntity e : mobs) {
            double d = e.position().distanceTo(pos);
            String w = null;
            if (e instanceof Creeper && d < cfg.safetyCreeperRadius) w = "creeper at " + Math.round(d);
            else if (d < cfg.safetyMeleeRadius) w = Json.itemIdOf(e) + " at " + Math.round(d);
            else if (e instanceof RangedAttackMob && d < cfg.safetyRangedRadius && e.hasLineOfSight(p)) w = Json.itemIdOf(e) + " aiming from " + Math.round(d);
            if (w != null && (worst == null || d < worst.position().distanceTo(pos))) {
                worst = e;
                what = w;
            }
        }
        if (worst != null) return new Threat(what, pos.subtract(worst.position()).multiply(1, 0, 1));
        if (hurt) return new Threat("took damage", Vec3.ZERO);
        return null;
    }

    private void startEvade(Minecraft mc, LocalPlayer p, Threat t) {
        boolean first = !"evade".equals(active);
        active = "evade";
        reason = t.what;
        evadeMoves = first ? 1 : evadeMoves + 1;
        if (first) {
            PrinterAdapter.stopQuietly();
            event("evading: " + t.what);
        }
        if (!p.getAbilities().flying && p.getAbilities().mayfly) {
            p.getAbilities().flying = true;
            p.onUpdateAbilities();
        }
        Vec3 pos = p.position();
        int up = headroom(mc, p, 10);
        Vec3 away = t.away.lengthSqr() > 1e-4 ? t.away.normalize().scale(up < 4 ? 8 : 4) : Vec3.ZERO;
        Vec3 target = pos.add(away.x, up, away.z);
        BlockPilotMod.CONTROL.start(Control.gotoTask(target, 1.0, 120));
    }

    /** Free blocks straight up (two-high column), at most `max`. */
    private static int headroom(Minecraft mc, LocalPlayer p, int max) {
        BlockPos base = p.blockPosition();
        for (int i = 1; i <= max; i++) {
            if (!mc.level.getBlockState(base.above(i + 1)).isAir()) return i - 1;
        }
        return max;
    }

    private static int dropBelow(Minecraft mc, LocalPlayer p) {
        BlockPos base = p.blockPosition();
        for (int i = 1; i <= 4; i++) {
            if (!mc.level.getBlockState(base.below(i)).isAir()) return i - 1;
        }
        return 4;
    }

    /**
     * Find food (emergency: golden apples first) and make sure it sits in the hotbar.
     * Returns the hotbar slot, or -1 if there is nothing suitable.
     */
    private static int prepareFood(Minecraft mc, LocalPlayer p, boolean emergency, boolean canEatNormal) {
        var inv = p.getInventory();
        List<String> order = new java.util.ArrayList<>();
        if (emergency) order.addAll(EMERGENCY_FOODS);
        if (canEatNormal) order.addAll(FOODS);
        for (String id : order) {
            int slot = -1;
            for (int i = 0; i < 36; i++) {
                ItemStack s = inv.getItem(i);
                if (!s.isEmpty() && Json.itemId(s.getItem()).equals(id)) {
                    slot = i;
                    if (i < 9) break;
                }
            }
            if (slot < 0) continue;
            if (slot < 9) return slot;
            int target = emptyHotbar(inv);
            if (target < 0) target = 8;
            // Inventory menu: main slots 9-35 keep their index; SWAP with button = hotbar index.
            mc.gameMode.handleContainerInput(p.inventoryMenu.containerId, slot, target, ContainerInput.SWAP, p);
            return target;
        }
        return -1;
    }

    private static int emptyHotbar(net.minecraft.world.entity.player.Inventory inv) {
        for (int i = 0; i < 9; i++) if (inv.getItem(i).isEmpty()) return i;
        return -1;
    }
}

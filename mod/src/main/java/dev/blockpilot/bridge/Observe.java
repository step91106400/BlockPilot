package dev.blockpilot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.screens.Screen;
import net.minecraft.client.gui.screens.inventory.AbstractContainerScreen;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.BlockPos;
import net.minecraft.core.component.DataComponents;
import net.minecraft.network.chat.Component;
import net.minecraft.tags.BlockTags;
import net.minecraft.tags.FluidTags;
import net.minecraft.world.entity.player.Inventory;
import net.minecraft.world.inventory.AbstractContainerMenu;
import net.minecraft.world.inventory.Slot;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.item.component.ItemContainerContents;
import net.minecraft.world.item.component.ItemLore;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.level.block.Block;
import net.minecraft.world.phys.shapes.Shapes;
import net.minecraft.world.phys.shapes.VoxelShape;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.HitResult;

import net.minecraft.world.entity.item.ItemEntity;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.Vec3;

import java.util.Comparator;
import java.util.HashMap;
import java.util.IdentityHashMap;
import java.util.List;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.TreeMap;

final class Observe {
    private Observe() {}

    /** "Block{minecraft:oak_stairs}[facing=east]" -> "minecraft:oak_stairs[facing=east]" */
    static String stateString(BlockState s) {
        return s.toString().replaceFirst("^Block\\{([^}]*)}", "$1");
    }

    static JsonObject status() {
        Minecraft mc = Minecraft.getInstance();
        LocalPlayer p = mc.player;
        JsonObject o = new JsonObject();
        o.addProperty("paused", BlockPilotMod.paused);
        o.addProperty("window_active", mc.isWindowActive());
        Screen screen = mc.gui.screen();
        o.addProperty("screen", screen == null ? null : screen.getClass().getSimpleName());
        o.addProperty("screen_title", screen == null ? null : screen.getTitle().getString());
        o.addProperty("in_world", p != null && mc.level != null);
        o.add("task", BlockPilotMod.CONTROL.status());
        o.add("safety", Safety.INSTANCE.status());
        if (p == null || mc.level == null) return o;

        if (mc.getConnection() != null && mc.getConnection().getServerData() != null) {
            o.addProperty("server", mc.getConnection().getServerData().ip);
        }
        o.addProperty("player_name", p.getGameProfile().name());
        o.addProperty("dimension", mc.level.dimension().identifier().toString());
        o.add("pos", Json.vec(p.position()));
        o.add("block_pos", Json.pos(p.blockPosition()));
        o.addProperty("yaw", Math.round(p.getYRot() * 10) / 10.0);
        o.addProperty("pitch", Math.round(p.getXRot() * 10) / 10.0);
        o.addProperty("health", p.getHealth());
        o.addProperty("food", p.getFoodData().getFoodLevel());
        o.addProperty("gamemode", mc.gameMode == null ? null : mc.gameMode.getPlayerMode().getName());
        o.addProperty("flying", p.getAbilities().flying);
        o.addProperty("may_fly", p.getAbilities().mayfly);
        o.addProperty("on_ground", p.onGround());
        o.addProperty("selected_slot", p.getInventory().getSelectedSlot());
        o.add("held", stackJson(p.getInventory().getSelectedItem()));
        HitResult hit = mc.hitResult;
        if (hit instanceof BlockHitResult bh && hit.getType() == HitResult.Type.BLOCK) {
            JsonObject t = new JsonObject();
            t.add("pos", Json.pos(bh.getBlockPos()));
            t.addProperty("face", bh.getDirection().getName());
            t.addProperty("block", stateString(mc.level.getBlockState(bh.getBlockPos())));
            o.add("target", t);
        }
        o.addProperty("chat_last_seq", BlockPilotMod.CHAT.since(Long.MAX_VALUE, 0).get("last_seq").getAsLong());
        return o;
    }

    static JsonElement stackJson(ItemStack s) {
        if (s == null || s.isEmpty()) return null;
        JsonObject o = new JsonObject();
        o.addProperty("id", Json.itemId(s.getItem()));
        o.addProperty("count", s.getCount());
        o.addProperty("name", s.getHoverName().getString());
        // the runtime picks a pickaxe without silk touch for ice (silk touch keeps the ice, no water) and paces
        // flights by how fast it digs (efficiency)
        JsonObject ench = new JsonObject();
        for (var en : s.getEnchantments().entrySet())
            en.getKey().unwrapKey().ifPresent(k -> ench.addProperty(k.identifier().getPath(), en.getIntValue()));
        if (ench.size() > 0) o.add("enchants", ench);
        ItemContainerContents contents = s.get(DataComponents.CONTAINER);
        if (contents != null) {
            Map<String, Integer> inner = new TreeMap<>();
            contents.nonEmptyItemCopyStream().forEach(i -> inner.merge(Json.itemId(i.getItem()), i.getCount(), Integer::sum));
            JsonObject c = new JsonObject();
            inner.forEach(c::addProperty);
            o.add("contents", c);
        }
        return o;
    }

    static JsonObject inventory() {
        LocalPlayer p = requirePlayer();
        Inventory inv = p.getInventory();
        JsonArray slots = new JsonArray();
        Map<String, Integer> loose = new TreeMap<>();
        Map<String, Integer> inShulkers = new TreeMap<>();
        int empty = 0;
        for (int i = 0; i < inv.getContainerSize(); i++) {
            ItemStack s = inv.getItem(i);
            if (s.isEmpty()) {
                if (i < Inventory.INVENTORY_SIZE) empty++;
                continue;
            }
            JsonObject e = stackJson(s).getAsJsonObject();
            e.addProperty("slot", i);
            slots.add(e);
            loose.merge(Json.itemId(s.getItem()), s.getCount(), Integer::sum);
            ItemContainerContents c = s.get(DataComponents.CONTAINER);
            if (c != null) {
                c.nonEmptyItemCopyStream().forEach(it -> inShulkers.merge(Json.itemId(it.getItem()), it.getCount(), Integer::sum));
            }
        }
        JsonObject o = new JsonObject();
        o.addProperty("selected_slot", inv.getSelectedSlot());
        o.addProperty("empty_main_slots", empty);
        o.addProperty("enchants_known", true);      // slots list their enchantments (older mods did not)
        o.add("slots", slots);
        JsonObject l = new JsonObject();
        loose.forEach(l::addProperty);
        o.add("totals", l);
        JsonObject sh = new JsonObject();
        inShulkers.forEach(sh::addProperty);
        o.add("in_shulkers", sh);
        o.addProperty("note", "slots 0-8 hotbar, 9-35 main, 36-39 armor, 40 offhand");
        return o;
    }

    /** Box query, palette-encoded. Optional physics facts use their own palette: collision shapes can depend
     * on position even when two cells have the same block state. Ordinary queries do no shape work. */
    static JsonObject blocks(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        if (mc.level == null) throw new RpcException("NOT_IN_WORLD", "no level");
        int x1 = Json.reqInt(p, "x1"), y1 = Json.reqInt(p, "y1"), z1 = Json.reqInt(p, "z1");
        int x2 = Json.reqInt(p, "x2"), y2 = Json.reqInt(p, "y2"), z2 = Json.reqInt(p, "z2");
        int minX = Math.min(x1, x2), minY = Math.min(y1, y2), minZ = Math.min(z1, z2);
        int maxX = Math.max(x1, x2), maxY = Math.max(y1, y2), maxZ = Math.max(z1, z2);
        long vol = (long) (maxX - minX + 1) * (maxY - minY + 1) * (maxZ - minZ + 1);
        if (vol > BlockPilotMod.config.maxBlocksPerQuery) {
            throw new RpcException("TOO_LARGE", "box has " + vol + " blocks, max " + BlockPilotMod.config.maxBlocksPerQuery);
        }
        Map<String, Integer> palette = new LinkedHashMap<>();
        JsonArray data = new JsonArray();
        boolean physics = Json.optBool(p, "physics", false);
        Map<String, Integer> physicsPalette = new LinkedHashMap<>();
        JsonArray physicsData = new JsonArray();
        Map<VoxelShape, Boolean> supportCache = new IdentityHashMap<>();
        BlockPos.MutableBlockPos m = new BlockPos.MutableBlockPos();
        for (int y = minY; y <= maxY; y++)
            for (int z = minZ; z <= maxZ; z++)
                for (int x = minX; x <= maxX; x++) {
                    m.set(x, y, z);
                    boolean loaded = mc.level.hasChunkAt(m);
                    BlockState state = loaded ? mc.level.getBlockState(m) : null;
                    String key = loaded ? stateString(state) : "?unloaded";
                    data.add(palette.computeIfAbsent(key, k -> palette.size()));
                    if (physics) {
                        JsonObject facts = new JsonObject();
                        facts.addProperty("loaded", loaded);
                        if (loaded) {
                            var fluid = state.getFluidState();
                            VoxelShape collision = state.getCollisionShape(mc.level, m);
                            facts.addProperty("fluid", fluid.isEmpty() ? "none" : fluid.is(FluidTags.WATER) ? "water"
                                : fluid.is(FluidTags.LAVA) ? "lava" : "other");
                            facts.addProperty("collision", !collision.isEmpty());
                            facts.addProperty("supports_drops", supportCache.computeIfAbsent(collision, Observe::supportsDrops));
                            facts.addProperty("hazard", state.is(BlockTags.FIRE));
                        }
                        String encoded = facts.toString();
                        physicsData.add(physicsPalette.computeIfAbsent(encoded, k -> physicsPalette.size()));
                    }
                }
        JsonObject o = new JsonObject();
        JsonArray pal = new JsonArray();
        palette.keySet().forEach(pal::add);
        o.add("min", Json.pos(new BlockPos(minX, minY, minZ)));
        o.add("max", Json.pos(new BlockPos(maxX, maxY, maxZ)));
        o.add("palette", pal);
        o.add("data", data);
        o.addProperty("order", "y,z,x ascending");
        if (physics) {
            JsonObject facts = new JsonObject();
            JsonArray entries = new JsonArray();
            physicsPalette.keySet().forEach(k -> entries.add(com.google.gson.JsonParser.parseString(k)));
            facts.add("palette", entries);
            facts.add("data", physicsData);
            o.add("physics", facts);
        }
        return o;
    }

    /** Every vertical line through this cell meets collision. Slabs and stairs can catch drops too; a fence
     * or a narrow post cannot prove that a randomly pushed drop stays here. Fluids/hazards are checked separately. */
    private static boolean supportsDrops(VoxelShape collision) {
        if (collision.isEmpty()) return false;
        if (Block.isShapeFullBlock(collision)) return true;
        VoxelShape footprint = Shapes.empty();
        for (AABB b : collision.toAabbs())
            footprint = Shapes.or(footprint, Shapes.box(b.minX, 0, b.minZ, b.maxX, 1, b.maxZ));
        return Block.isShapeFullBlock(footprint);
    }

    /** Dropped item entities within `radius` blocks (default 24), nearest first. */
    static JsonObject itemsNearby(JsonObject p) {
        LocalPlayer pl = requirePlayer();
        double r = Math.min(64, Json.optDouble(p, "radius", 24));
        Vec3 c = pl.position();
        List<ItemEntity> found = Minecraft.getInstance().level.getEntitiesOfClass(ItemEntity.class,
            new AABB(c.x - r, c.y - r, c.z - r, c.x + r, c.y + r, c.z + r));
        found.sort(Comparator.comparingDouble(e -> e.position().distanceToSqr(c)));
        JsonArray arr = new JsonArray();
        Map<String, Integer> totals = new TreeMap<>();
        for (ItemEntity e : found) {
            ItemStack s = e.getItem();
            JsonObject o = new JsonObject();
            o.add("pos", Json.vec(e.position()));
            o.addProperty("id", Json.itemId(s.getItem()));
            o.addProperty("count", s.getCount());
            o.addProperty("age_ticks", e.getAge());
            o.addProperty("on_ground", e.onGround());
            if (arr.size() < 100) arr.add(o);
            totals.merge(Json.itemId(s.getItem()), s.getCount(), Integer::sum);
        }
        JsonObject out = new JsonObject();
        out.addProperty("count", found.size());
        JsonObject t = new JsonObject();
        totals.forEach(t::addProperty);
        out.add("totals", t);
        out.add("items", arr);
        return out;
    }

    static JsonObject container() {
        Minecraft mc = Minecraft.getInstance();
        Screen screen = mc.gui.screen();
        JsonObject o = new JsonObject();
        if (!(screen instanceof AbstractContainerScreen<?> cs)) {
            o.addProperty("open", false);
            o.addProperty("screen", screen == null ? null : screen.getClass().getSimpleName());
            return o;
        }
        AbstractContainerMenu menu = cs.getMenu();
        o.addProperty("open", true);
        o.addProperty("title", screen.getTitle().getString());
        o.addProperty("container_id", menu.containerId);
        int containerSlots = 0;
        JsonArray items = new JsonArray();
        Map<String, Integer> totals = new HashMap<>();
        for (Slot slot : menu.slots) {
            boolean playerInv = slot.container instanceof Inventory;
            if (!playerInv) containerSlots++;
            ItemStack s = slot.getItem();
            if (s.isEmpty()) continue;
            JsonObject e = stackJson(s).getAsJsonObject();
            e.addProperty("slot", slot.index);
            e.addProperty("player_inv", playerInv);
            ItemLore lore = s.get(DataComponents.LORE);
            if (lore != null && !lore.lines().isEmpty()) {
                JsonArray la = new JsonArray();
                for (Component line : lore.lines()) la.add(line.getString());
                e.add("lore", la);
            }
            items.add(e);
            if (!playerInv) totals.merge(Json.itemId(s.getItem()), s.getCount(), Integer::sum);
        }
        o.addProperty("container_slots", containerSlots);
        o.addProperty("total_slots", menu.slots.size());
        o.add("carried", stackJson(menu.getCarried()));
        o.add("items", items);
        JsonObject t = new JsonObject();
        new TreeMap<>(totals).forEach(t::addProperty);
        o.add("container_totals", t);
        return o;
    }

    static LocalPlayer requirePlayer() {
        LocalPlayer p = Minecraft.getInstance().player;
        if (p == null) throw new RpcException("NOT_IN_WORLD", "player is not in a world");
        return p;
    }
}

package dev.blockpilot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;
import net.minecraft.client.Minecraft;
import net.minecraft.core.BlockPos;
import net.minecraft.tags.FluidTags;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.level.material.FluidState;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.shapes.VoxelShape;

import java.util.Base64;
import java.util.IdentityHashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.zip.Deflater;

/**
 * What a flying body can pass through, for path planning: one byte per block, an index into a palette that says
 * what kind of cell it is and, for blocks you bump into, their collision boxes (a slab, a hopper, a fence are not
 * full cubes). Much larger boxes than `blocks` allow, deflated and base64 encoded. Order: y, then z, then x.
 */
final class Voxels {
    private Voxels() {}

    // no collision, but flying through them hurts, slows or traps
    private static final Set<String> DANGER = Set.of(
        "fire", "soul_fire", "cactus", "magma_block", "powder_snow", "sweet_berry_bush", "wither_rose", "cobweb",
        "campfire", "soul_campfire", "bubble_column", "nether_portal", "end_portal", "end_gateway", "pointed_dripstone");
    // a body passing through them fires a signal
    private static final String[] AVOID_SUFFIX = {"pressure_plate", "tripwire"};

    static JsonObject voxels(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        if (mc.level == null) throw new RpcException("NOT_IN_WORLD", "no level");
        int x1 = Json.reqInt(p, "x1"), y1 = Json.reqInt(p, "y1"), z1 = Json.reqInt(p, "z1");
        int x2 = Json.reqInt(p, "x2"), y2 = Json.reqInt(p, "y2"), z2 = Json.reqInt(p, "z2");
        int minX = Math.min(x1, x2), minY = Math.min(y1, y2), minZ = Math.min(z1, z2);
        int maxX = Math.max(x1, x2), maxY = Math.max(y1, y2), maxZ = Math.max(z1, z2);
        long vol = (long) (maxX - minX + 1) * (maxY - minY + 1) * (maxZ - minZ + 1);
        if (vol > BlockPilotMod.config.maxVoxelVolume) {
            throw new RpcException("TOO_LARGE", "box has " + vol + " blocks, max " + BlockPilotMod.config.maxVoxelVolume);
        }
        Map<String, Integer> palette = new LinkedHashMap<>();
        Map<BlockState, Integer> byState = new IdentityHashMap<>();
        byte[] data = new byte[(int) vol];
        int unloaded = index(palette, "{\"k\":\"unloaded\"}");
        BlockPos.MutableBlockPos m = new BlockPos.MutableBlockPos();
        int i = 0;
        for (int y = minY; y <= maxY; y++)
            for (int z = minZ; z <= maxZ; z++)
                for (int x = minX; x <= maxX; x++) {
                    m.set(x, y, z);
                    int idx;
                    if (!mc.level.hasChunkAt(m)) idx = unloaded;
                    else {
                        BlockState s = mc.level.getBlockState(m);
                        Integer known = byState.get(s);
                        if (known == null) {
                            known = index(palette, entry(s, s.getCollisionShape(mc.level, m)));
                            byState.put(s, known);
                        }
                        idx = known;
                    }
                    data[i++] = (byte) idx;
                }
        JsonObject o = new JsonObject();
        o.add("min", Json.pos(new BlockPos(minX, minY, minZ)));
        o.add("max", Json.pos(new BlockPos(maxX, maxY, maxZ)));
        JsonArray pal = new JsonArray();
        palette.keySet().forEach(k -> pal.add(com.google.gson.JsonParser.parseString(k)));
        o.add("palette", pal);
        o.addProperty("data", Base64.getEncoder().encodeToString(deflate(data)));
        o.addProperty("order", "y,z,x ascending; deflate, base64");
        return o;
    }

    // stands for every kind past the 254th (one byte a cell): treated as a tall solid block, so never flown into
    private static final String OVERFLOW = "{\"k\":\"solid\",\"b\":[[0,0,0,1,1.5,1]]}";

    /** Palette entries as JSON text (also the key that merges equal ones). */
    private static int index(Map<String, Integer> palette, String key) {
        Integer known = palette.get(key);
        if (known != null) return known;
        if (palette.size() >= 254) return palette.computeIfAbsent(OVERFLOW, k -> palette.size());
        palette.put(key, palette.size());
        return palette.size() - 1;
    }

    private static String entry(BlockState s, VoxelShape shape) {
        String id = Observe.stateString(s).replaceFirst("\\[.*$", "").replaceFirst("^minecraft:", "");
        if (!shape.isEmpty()) {
            StringBuilder b = new StringBuilder("{\"k\":\"solid\",\"b\":[");
            List<AABB> boxes = shape.toAabbs();
            if (boxes.size() > 6) boxes = List.of(shape.bounds());     // a rough outline is enough
            for (int j = 0; j < boxes.size(); j++) {
                AABB a = boxes.get(j);
                if (j > 0) b.append(',');
                b.append('[').append(r(a.minX)).append(',').append(r(a.minY)).append(',').append(r(a.minZ)).append(',')
                    .append(r(a.maxX)).append(',').append(r(a.maxY)).append(',').append(r(a.maxZ)).append(']');
            }
            return b.append("]}").toString();
        }
        FluidState fs = s.getFluidState();
        if (fs.is(FluidTags.LAVA) || DANGER.contains(id)) return "{\"k\":\"danger\",\"id\":\"" + id + "\"}";
        for (String suf : AVOID_SUFFIX) if (id.endsWith(suf)) return "{\"k\":\"avoid\",\"id\":\"" + id + "\"}";
        if (fs.is(FluidTags.WATER)) return "{\"k\":\"water\"}";
        return "{\"k\":\"air\"}";
    }

    private static String r(double v) {
        double q = Math.round(v * 1000) / 1000.0;
        return q == Math.rint(q) ? Long.toString((long) q) : Double.toString(q);
    }

    private static byte[] deflate(byte[] in) {
        Deflater d = new Deflater(Deflater.BEST_SPEED);
        d.setInput(in);
        d.finish();
        java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream(Math.max(64, in.length / 8));
        byte[] buf = new byte[65536];
        while (!d.finished()) out.write(buf, 0, d.deflate(buf));
        d.end();
        return out.toByteArray();
    }
}

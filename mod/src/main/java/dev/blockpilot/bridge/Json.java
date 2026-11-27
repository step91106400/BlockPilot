package dev.blockpilot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;
import net.minecraft.core.BlockPos;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.world.item.Item;
import net.minecraft.world.phys.Vec3;

final class Json {
    private Json() {}

    static int reqInt(JsonObject p, String key) {
        if (!p.has(key)) throw new RpcException("BAD_PARAMS", "missing '" + key + "'");
        return p.get(key).getAsInt();
    }

    static double reqDouble(JsonObject p, String key) {
        if (!p.has(key)) throw new RpcException("BAD_PARAMS", "missing '" + key + "'");
        return p.get(key).getAsDouble();
    }

    static String reqString(JsonObject p, String key) {
        if (!p.has(key)) throw new RpcException("BAD_PARAMS", "missing '" + key + "'");
        return p.get(key).getAsString();
    }

    static int optInt(JsonObject p, String key, int def) {
        return p.has(key) && !p.get(key).isJsonNull() ? p.get(key).getAsInt() : def;
    }

    static long optLong(JsonObject p, String key, long def) {
        return p.has(key) && !p.get(key).isJsonNull() ? p.get(key).getAsLong() : def;
    }

    static double optDouble(JsonObject p, String key, double def) {
        return p.has(key) && !p.get(key).isJsonNull() ? p.get(key).getAsDouble() : def;
    }

    static boolean optBool(JsonObject p, String key, boolean def) {
        return p.has(key) && !p.get(key).isJsonNull() ? p.get(key).getAsBoolean() : def;
    }

    static String optString(JsonObject p, String key, String def) {
        return p.has(key) && !p.get(key).isJsonNull() ? p.get(key).getAsString() : def;
    }

    static BlockPos reqPos(JsonObject p) {
        return new BlockPos(reqInt(p, "x"), reqInt(p, "y"), reqInt(p, "z"));
    }

    static JsonArray pos(BlockPos p) {
        JsonArray a = new JsonArray();
        a.add(p.getX());
        a.add(p.getY());
        a.add(p.getZ());
        return a;
    }

    static JsonArray vec(Vec3 v) {
        JsonArray a = new JsonArray();
        a.add(Math.round(v.x * 100) / 100.0);
        a.add(Math.round(v.y * 100) / 100.0);
        a.add(Math.round(v.z * 100) / 100.0);
        return a;
    }

    static String itemId(Item item) {
        return BuiltInRegistries.ITEM.getKey(item).toString();
    }

    static String blockId(net.minecraft.world.level.block.Block block) {
        return BuiltInRegistries.BLOCK.getKey(block).toString();
    }

    static String itemIdOf(net.minecraft.world.entity.Entity e) {
        return BuiltInRegistries.ENTITY_TYPE.getKey(e.getType()).toString();
    }
}

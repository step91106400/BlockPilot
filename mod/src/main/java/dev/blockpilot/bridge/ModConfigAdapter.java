package dev.blockpilot.bridge;

import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import fi.dy.masa.malilib.config.IConfigBase;
import fi.dy.masa.malilib.config.IConfigBoolean;
import fi.dy.masa.malilib.config.IStringRepresentable;
import fi.dy.masa.malilib.interfaces.IStringValue;

import java.lang.reflect.Field;
import java.lang.reflect.Modifier;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Read/write malilib-based mod options (Tweakeroo, TweakerMore) by name, the way their config GUIs do.
 * Changes are in-memory only. Options are discovered reflectively from each mod's config holder classes.
 */
final class ModConfigAdapter {
    private static final Map<String, List<String>> HOLDERS = Map.of(
        "tweakeroo", List.of("fi.dy.masa.tweakeroo.config.FeatureToggle", "fi.dy.masa.tweakeroo.config.Configs$Generic",
                             "fi.dy.masa.tweakeroo.config.Configs$Disable", "fi.dy.masa.tweakeroo.config.Configs$Fixes"),
        "tweakermore", List.of("me.fallenbreath.tweakermore.config.TweakerMoreConfigs"));
    private static final Map<String, Map<String, IConfigBase>> cache = new LinkedHashMap<>();

    private ModConfigAdapter() {}

    private static Map<String, IConfigBase> options(String mod) {
        List<String> holders = HOLDERS.get(mod);
        if (holders == null) throw new RpcException("BAD_PARAMS", "mod must be one of " + HOLDERS.keySet());
        return cache.computeIfAbsent(mod, m -> {
            Map<String, IConfigBase> out = new LinkedHashMap<>();
            for (String cls : holders) {
                try {
                    Class<?> c = Class.forName(cls);
                    if (c.isEnum()) {
                        for (Object o : c.getEnumConstants()) if (o instanceof IConfigBase cb) out.put(cb.getName(), cb);
                    }
                    for (Field f : c.getFields()) {
                        if (Modifier.isStatic(f.getModifiers()) && IConfigBase.class.isAssignableFrom(f.getType())) {
                            IConfigBase cb = (IConfigBase) f.get(null);
                            if (cb != null) out.put(cb.getName(), cb);
                        }
                    }
                } catch (ReflectiveOperationException | LinkageError e) {
                    BlockPilotMod.LOG.debug("config holder {} unavailable: {}", cls, e.toString());
                }
            }
            if (out.isEmpty()) throw new RpcException("MOD_NOT_FOUND", mod + " is not installed or has no readable options");
            return out;
        });
    }

    private static IConfigBase find(String mod, String name) {
        IConfigBase c = options(mod).get(name);
        if (c == null) throw new RpcException("UNKNOWN_OPTION", mod + " has no option '" + name + "'");
        return c;
    }

    static String valueOf(IConfigBase c) {
        if (c instanceof IConfigBoolean b) return Boolean.toString(b.getBooleanValue());
        return c instanceof IStringValue v ? v.getStringValue() : null;
    }

    static String setValue(String mod, String name, String value) {
        IConfigBase c = find(mod, name);
        if (c instanceof IConfigBoolean b) b.setBooleanValue(Boolean.parseBoolean(value));
        else if (c instanceof IStringRepresentable r) r.setValueFromString(value);
        else throw new RpcException("READ_ONLY", name + " cannot be set");
        return valueOf(c);
    }

    /** {"mod": "...", "names": [...]} -> values; without names, all options. */
    static JsonElement get(JsonObject p) {
        String mod = Json.reqString(p, "mod");
        JsonObject out = new JsonObject();
        if (p.has("names")) {
            for (JsonElement n : p.getAsJsonArray("names")) out.addProperty(n.getAsString(), valueOf(find(mod, n.getAsString())));
        } else {
            options(mod).forEach((k, v) -> out.addProperty(k, valueOf(v)));
        }
        return out;
    }

    /**
     * {"mod": "...", "values": {"name": "value"}, "temporary": bool} -> new values. Temporary values remember
     * the user's own value the first time and are undone by {@link #restoreTemporary}, suspended while the
     * agent is paused and before the game saves its configs on exit.
     */
    static JsonElement set(JsonObject p) {
        String mod = Json.reqString(p, "mod");
        if (!p.has("values")) throw new RpcException("BAD_PARAMS", "pass {\"mod\":..., \"values\": {...}}");
        boolean temporary = Json.optBool(p, "temporary", false);
        JsonObject out = new JsonObject();
        for (Map.Entry<String, JsonElement> e : p.getAsJsonObject("values").entrySet()) {
            String key = mod + "\0" + e.getKey(), value = e.getValue().getAsString();
            if (temporary) {
                originals.putIfAbsent(key, valueOf(find(mod, e.getKey())));
                overrides.put(key, value);
            } else {
                originals.remove(key);      // the caller now owns this option outright
                overrides.remove(key);
            }
            out.addProperty(e.getKey(), suspended && temporary ? valueOf(find(mod, e.getKey()))
                                                              : setValue(mod, e.getKey(), value));
        }
        return out;
    }

    private static final Map<String, String> originals = new LinkedHashMap<>();   // "mod\0name" -> user's value
    private static final Map<String, String> overrides = new LinkedHashMap<>();   // "mod\0name" -> job value
    private static boolean suspended;

    private static void applyAll(Map<String, String> values) {
        values.forEach((key, value) -> {
            String[] k = key.split("\0", 2);
            try {
                setValue(k[0], k[1], value);
            } catch (RuntimeException e) {
                BlockPilotMod.LOG.warn("could not set {}.{}: {}", k[0], k[1], e.toString());
            }
        });
    }

    /** Put the user's own values back for as long as the agent is paused. */
    static void suspend() {
        suspended = true;
        applyAll(originals);
    }

    static void resume() {
        suspended = false;
        applyAll(overrides);
    }

    /** Undo every temporary value (end of a job). */
    static JsonElement restoreTemporary(JsonObject p) {
        applyAll(originals);
        JsonObject out = new JsonObject();
        originals.forEach((k, v) -> out.addProperty(k.replace('\0', '.'), v));
        originals.clear();
        overrides.clear();
        return out;
    }
}

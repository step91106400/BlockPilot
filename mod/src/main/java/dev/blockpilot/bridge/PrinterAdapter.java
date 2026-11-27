package dev.blockpilot.bridge;

import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonArray;
import fi.dy.masa.malilib.config.IConfigBase;
import fi.dy.masa.malilib.config.IConfigStringList;
import fi.dy.masa.malilib.config.IStringRepresentable;
import fi.dy.masa.malilib.interfaces.IStringValue;

import java.util.List;
import java.util.Map;

/**
 * Drives Litematica Printer (Hana fork) through its malilib config objects. The printer has no API,
 * so we look up {@code Configs.OPTIONS} reflectively and set values by name, exactly like its GUI does.
 * Changes are in-memory; they are not written to the printer's config file.
 */
final class PrinterAdapter {
    private static final String CONFIGS_CLASS = "me.aleksilassila.litematica.printer.config.Configs";
    private static List<?> cached;

    private PrinterAdapter() {}

    private static List<?> options() {
        if (cached == null) {
            try {
                cached = (List<?>) Class.forName(CONFIGS_CLASS).getField("OPTIONS").get(null);
            } catch (ReflectiveOperationException | LinkageError e) {
                throw new RpcException("NO_PRINTER", "Litematica Printer not found: " + e);
            }
        }
        return cached;
    }

    private static IConfigBase find(String name) {
        for (Object o : options()) {
            if (o instanceof IConfigBase c && c.getName().equalsIgnoreCase(name)) return c;
        }
        throw new RpcException("UNKNOWN_OPTION", "printer has no option '" + name + "'; call printer_config to list them");
    }

    private static String valueOf(IConfigBase c) {
        return c instanceof IStringValue v ? v.getStringValue() : null;
    }

    /** Plain options as a string, string lists (e.g. printSkipList) as an array. */
    private static JsonElement jsonOf(IConfigBase c) {
        if (c instanceof IConfigStringList l) {
            JsonArray a = new JsonArray();
            l.getStrings().forEach(a::add);
            return a;
        }
        String v = valueOf(c);
        return v == null ? com.google.gson.JsonNull.INSTANCE : new com.google.gson.JsonPrimitive(v);
    }

    static JsonElement config(JsonObject p) {
        JsonObject out = new JsonObject();
        if (p.has("names")) {
            for (JsonElement n : p.getAsJsonArray("names")) out.add(n.getAsString(), jsonOf(find(n.getAsString())));
        } else {
            for (Object o : options()) if (o instanceof IConfigBase c) out.add(c.getName(), jsonOf(c));
        }
        return out;
    }

    static JsonElement set(JsonObject p) {
        if (!p.has("values")) throw new RpcException("BAD_PARAMS", "pass {\"values\": {\"option\": \"value\"}}");
        JsonObject out = new JsonObject();
        for (Map.Entry<String, JsonElement> e : p.getAsJsonObject("values").entrySet()) {
            if (e.getValue().isJsonArray()) {
                if (!(find(e.getKey()) instanceof IConfigStringList l))
                    throw new RpcException("BAD_PARAMS", e.getKey() + " is not a list option");
                List<String> items = new java.util.ArrayList<>();
                e.getValue().getAsJsonArray().forEach(x -> items.add(x.getAsString()));
                l.setStrings(items);
                out.add(e.getKey(), jsonOf(l));
            } else {
                out.addProperty(e.getKey(), setOne(e.getKey(), e.getValue().getAsString()));
            }
        }
        return out;
    }

    private static String setOne(String name, String value) {
        IConfigBase c = find(name);
        if (!(c instanceof IStringRepresentable r)) throw new RpcException("READ_ONLY", name + " cannot be set from a string");
        r.setValueFromString(value);
        return valueOf(c);
    }

    /** mode: printer | mine | fill | fluid. Uses single-mode switching and turns the master switch on. */
    static JsonElement start(JsonObject p) {
        if (p.has("scope")) {
            PrinterScope.begin(p.getAsJsonObject("scope"));
        } else if (PrinterScope.active()) {
            throw new RpcException("BAD_PARAMS", "stop the scoped printer before starting without a range");
        }
        JsonObject out = new JsonObject();
        out.addProperty("modeSwitch", setOne("modeSwitch", "single"));
        out.addProperty("printerMode", setOne("printerMode", Json.optString(p, "mode", "printer")));
        out.addProperty("workingSwitch", setOne("workingSwitch", "true"));
        return out;
    }

    static JsonElement stop() {
        JsonObject out = new JsonObject();
        out.addProperty("workingSwitch", setOne("workingSwitch", "false"));
        PrinterScope.clear();
        return out;
    }

    static void stopQuietly() {
        try {
            stop();
        } catch (RuntimeException ignored) {
        }
    }
}

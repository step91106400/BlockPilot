package dev.blockpilot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import net.minecraft.client.Minecraft;

import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import java.util.function.Function;

/** Method table. Handlers are invoked on the client thread. */
final class Rpc {
    private static final Map<String, Function<JsonObject, JsonElement>> METHODS = new TreeMap<>();
    /** Methods that move the player or change the world; refused while paused. */
    private static final Set<String> CONTROL = Set.of(
        "select_slot", "send_command", "send_chat", "container_click", "container_close", "open_server_menu",
        "set_flying", "look", "goto", "path", "hold_keys", "break_block", "break_list", "use_block", "inventory_swap",
        "inventory_gather",
        "printer_set", "printer_start", "use_item_at", "place_facing", "render_distance");

    static {
        METHODS.put("methods", p -> {
            JsonArray a = new JsonArray();
            METHODS.keySet().forEach(a::add);
            return a;
        });
        METHODS.put("status", p -> Observe.status());
        METHODS.put("input_debug", p -> {
            Minecraft mc = Minecraft.getInstance();
            JsonObject o = new JsonObject();
            o.addProperty("window_active", mc.isWindowActive());
            o.addProperty("pause_key_down", BlockPilotMod.PAUSE_KEY.isDown());
            o.addProperty("pause_key_bound_to", BlockPilotMod.pauseKeyName());
            o.addProperty("paused", BlockPilotMod.paused);
            return o;
        });
        METHODS.put("inventory", p -> Observe.inventory());
        METHODS.put("blocks", Observe::blocks);
        METHODS.put("voxels", Voxels::voxels);
        METHODS.put("chat", p -> BlockPilotMod.CHAT.since(Json.optLong(p, "since", 0), Json.optInt(p, "limit", 50)));
        METHODS.put("container", p -> Observe.container());
        METHODS.put("items_nearby", Observe::itemsNearby);

        METHODS.put("select_slot", Actions::selectSlot);
        METHODS.put("render_distance", Actions::renderDistance);
        METHODS.put("send_command", Actions::sendCommand);
        METHODS.put("send_chat", Actions::sendChat);
        METHODS.put("container_click", Actions::containerClick);
        METHODS.put("container_close", p -> Actions.containerClose());
        METHODS.put("set_flying", Actions::setFlying);
        METHODS.put("look", Actions::look);
        METHODS.put("use_block", Actions::useBlock);
        METHODS.put("view_point", Aim::viewPoint);
        METHODS.put("use_item_at", Aim::useItemAt);
        METHODS.put("place_facing", Actions::placeFacing);

        METHODS.put("goto", p -> BlockPilotMod.CONTROL.start(Control.gotoTask(p)));
        METHODS.put("path", p -> BlockPilotMod.CONTROL.start(Control.pathTask(p)));
        METHODS.put("hold_keys",p -> BlockPilotMod.CONTROL.start(Control.holdKeysTask(p)));
        METHODS.put("break_block", p -> BlockPilotMod.CONTROL.start(Control.breakTask(p)));
        METHODS.put("break_list", p -> BlockPilotMod.CONTROL.start(Control.breakListTask(p)));
        METHODS.put("open_server_menu", p -> BlockPilotMod.CONTROL.start(Control.serverMenuTask()));
        METHODS.put("task", p -> BlockPilotMod.CONTROL.status());
        METHODS.put("task_cancel", p -> {
            BlockPilotMod.CONTROL.cancel(Minecraft.getInstance(), "cancelled by caller");
            return BlockPilotMod.CONTROL.status();
        });

        METHODS.put("lit_schematics", p -> LitematicaAdapter.schematics());
        METHODS.put("lit_placements", p -> LitematicaAdapter.placements());
        METHODS.put("lit_place", LitematicaAdapter::place);
        METHODS.put("lit_remove", LitematicaAdapter::remove);
        METHODS.put("lit_select", LitematicaAdapter::select);
        METHODS.put("lit_layer", LitematicaAdapter::layer);
        METHODS.put("lit_verify", LitematicaAdapter::verify);
        METHODS.put("lit_expected", LitematicaAdapter::expected);
        METHODS.put("inventory_swap", Actions::inventorySwap);
        METHODS.put("inventory_gather", Actions::inventoryGather);
        METHODS.put("best_tool", Actions::bestTool);

        METHODS.put("safety_arm", Safety.INSTANCE::arm);
        METHODS.put("safety", p -> Safety.INSTANCE.status());
        METHODS.put("mod_config", ModConfigAdapter::get);
        METHODS.put("mod_config_set", ModConfigAdapter::set);
        METHODS.put("mod_config_restore", ModConfigAdapter::restoreTemporary);

        METHODS.put("printer_config", PrinterAdapter::config);
        METHODS.put("printer_scope", p -> {
            JsonObject state = new JsonObject();
            state.addProperty("supported", PrinterScope.supported());
            state.addProperty("active", PrinterScope.active());
            return state;
        });
        METHODS.put("printer_set", PrinterAdapter::set);
        METHODS.put("printer_start", PrinterAdapter::start);
        METHODS.put("printer_stop", p -> PrinterAdapter.stop());
    }

    static JsonElement dispatch(String method, JsonObject params) {
        Function<JsonObject, JsonElement> fn = METHODS.get(method);
        if (fn == null) throw new RpcException("UNKNOWN_METHOD", method);
        Safety.INSTANCE.touch();
        if (CONTROL.contains(method)) {
            if (Safety.INSTANCE.hasExpiredLease())
                throw new RpcException("CONTROL_LEASE_EXPIRED", "runtime lease expired; resume the job to re-arm control");
            if (BlockPilotMod.paused) throw new RpcException("PAUSED", "the user paused the agent with the pause key (" + BlockPilotMod.pauseKeyName() + ")");
            if (Minecraft.getInstance().player == null) throw new RpcException("NOT_IN_WORLD", "player is not in a world");
            if (Safety.INSTANCE.isActive()) throw new RpcException("SAFETY", "safety reflex in control: " + Safety.INSTANCE.describe());
        }
        return fn.apply(params);
    }
}

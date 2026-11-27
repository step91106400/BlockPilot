package dev.blockpilot.bridge.mixin;

import dev.blockpilot.bridge.PrinterScope;
import me.aleksilassila.litematica.printer.printer.action.Action;
import me.aleksilassila.litematica.printer.printer.action.ActionPort;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.world.item.Item;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Redirect;

@Pseudo
@Mixin(targets = "me.aleksilassila.litematica.printer.handler.handlers.print.PrintPlacementExecutor", remap = false)
abstract class HanaPlacementMixin implements PrinterScope.Installed {
    @Redirect(method = "execute", at = @At(value = "INVOKE", target =
            "Lme/aleksilassila/litematica/printer/printer/action/Action;queueAction("
            + "Lme/aleksilassila/litematica/printer/printer/action/ActionPort;"
            + "Lnet/minecraft/core/BlockPos;Lnet/minecraft/core/Direction;Z"
            + "Lnet/minecraft/client/player/LocalPlayer;[Lnet/minecraft/world/item/Item;)Z"))
    private boolean blockpilot$queue(Action action, ActionPort port, BlockPos target, Direction side,
                                    boolean shift, LocalPlayer player, Item[] items) {
        if (!PrinterScope.targetReady(target)) return false;
        PrinterScope.enqueue(target);
        try {
            return action.queueAction(port, target, side, shift, player, items);
        } finally {
            PrinterScope.finishEnqueue();
        }
    }
}

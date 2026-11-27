package dev.blockpilot.bridge.mixin;

import dev.blockpilot.bridge.PrinterScope;
import me.aleksilassila.litematica.printer.printer.ActionManager;
import net.minecraft.client.player.LocalPlayer;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.Unique;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

@Pseudo
@Mixin(targets = "me.aleksilassila.litematica.printer.printer.ActionManager", remap = false)
abstract class HanaClickMixin implements PrinterScope.Installed {
    @Unique private PrinterScope.QueuedTarget blockpilot$target;

    @Shadow public abstract void cancelQueue();

    @Inject(method = "queueClick(Lnet/minecraft/core/BlockPos;Lnet/minecraft/core/Direction;"
            + "Lnet/minecraft/world/phys/Vec3;ZI[Lnet/minecraft/world/item/Item;"
            + "Lme/aleksilassila/litematica/printer/printer/ActionManager$ActionSource;)Z",
            at = @At("RETURN"))
    private void blockpilot$capture(CallbackInfoReturnable<Boolean> result) {
        if (result.getReturnValueZ()) blockpilot$target = PrinterScope.queuedTarget();
    }

    @Inject(method = "sendQueue", at = @At("HEAD"), cancellable = true)
    private void blockpilot$send(LocalPlayer player, CallbackInfoReturnable<ActionManager.SendResult> result) {
        if (!PrinterScope.canSend(blockpilot$target)) {
            cancelQueue();
            blockpilot$target = null;
            result.setReturnValue(ActionManager.SendResult.STALE_POSITION);
        }
    }
}

package dev.blockpilot.bridge.mixin;

import dev.blockpilot.bridge.PrintBounds;
import dev.blockpilot.bridge.PrinterScope;
import me.aleksilassila.litematica.printer.printer.PrinterBox;
import net.minecraft.core.BlockPos;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.ModifyVariable;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

import java.util.function.Predicate;

@Pseudo
@Mixin(targets = "me.aleksilassila.litematica.printer.handler.ModuleSelectionScope", remap = false)
abstract class HanaSelectionMixin implements PrinterScope.Installed {
    @ModifyVariable(method = "boxes", at = @At("HEAD"), argsOnly = true, ordinal = 0)
    private PrinterBox blockpilot$clip(PrinterBox scan) {
        PrintBounds bounds = PrinterScope.bounds();
        if (bounds == null || scan == null) return scan;
        PrintBounds clip = bounds.intersect(scan.minX, scan.minY, scan.minZ, scan.maxX, scan.maxY, scan.maxZ);
        return clip == null ? null : new PrinterBox(clip.minX(), clip.minY(), clip.minZ(),
                clip.maxX(), clip.maxY(), clip.maxZ());
    }

    @Inject(method = "contains", at = @At("HEAD"), cancellable = true)
    private void blockpilot$contains(BlockPos pos, CallbackInfoReturnable<Boolean> result) {
        if (!PrinterScope.contains(pos)) result.setReturnValue(false);
    }

    @Inject(method = "predicate", at = @At("RETURN"), cancellable = true)
    private void blockpilot$predicate(CallbackInfoReturnable<Predicate<BlockPos>> result) {
        Predicate<BlockPos> original = result.getReturnValue();
        result.setReturnValue(pos -> PrinterScope.contains(pos) && original.test(pos));
    }
}

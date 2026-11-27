package dev.blockpilot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import net.minecraft.client.Minecraft;
import net.minecraft.client.multiplayer.ClientLevel;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.BlockPos;
import net.minecraft.world.InteractionHand;
import net.minecraft.world.InteractionResult;
import net.minecraft.world.level.ClipContext;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.HitResult;
import net.minecraft.world.phys.Vec3;
import net.minecraft.world.phys.shapes.VoxelShape;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;

/**
 * Bucket use at an exact block. A bucket is not used "on" a block: it ray-casts along the player's view and
 * acts on the first block it meets, and a full bucket that meets the wrong block pours water beside it.
 * So positions are found where that ray meets the target, and the use is refused unless it still does.
 * fluid "none": pouring (the ray ignores fluids, like a full bucket); "source": filling (it stops at sources).
 * face (optional): the ray must meet that face of the target. A full bucket pours into the block beside the face
 * it meets, so lava poured onto a hopper's top must meet the top, not a side (it would run out beside it).
 */
final class Aim {
    private Aim() {}

    private static final double EYE = 1.62;
    private static final double MAX_DIST = 4.2;   // under the 4.5 reach, so a slightly-off arrival still reaches
    // arrival is only this exact (the runtime flies to a spot with tolerance 0.2): a spot counts only if the ray
    // meets the target from every eye position this far off. Without it, spots were picked whose ray grazed the
    // edge to the next block
    private static final double JITTER_XZ = 0.2;
    private static final double JITTER_Y = 0.1;

    private static ClipContext.Fluid fluidMode(JsonObject p) {
        return switch (Json.optString(p, "fluid", "none")) {
            case "none" -> ClipContext.Fluid.NONE;
            case "source" -> ClipContext.Fluid.SOURCE_ONLY;
            default -> throw new RpcException("BAD_PARAMS", "fluid must be none or source");
        };
    }

    private static net.minecraft.core.Direction faceOf(JsonObject p) {
        if (!p.has("face")) return null;
        net.minecraft.core.Direction d = net.minecraft.core.Direction.byName(Json.reqString(p, "face"));
        if (d == null) throw new RpcException("BAD_PARAMS", "face must be up/down/north/south/east/west");
        return d;
    }

    /** The point to look at: the middle of the block's outline (a rail's middle is low down), or of a fluid. */
    private static Vec3 aimPoint(ClientLevel level, BlockPos pos, ClipContext.Fluid fluid) {
        if (fluid == ClipContext.Fluid.SOURCE_ONLY) return new Vec3(pos.getX() + 0.5, pos.getY() + 0.4, pos.getZ() + 0.5);
        VoxelShape shape = level.getBlockState(pos).getShape(level, pos);
        if (shape.isEmpty()) return Vec3.atCenterOf(pos);
        return shape.bounds().getCenter().add(pos.getX(), pos.getY(), pos.getZ());
    }

    /**
     * Points to look at from this eye: the middle of each face of the outline that faces the eye, the face most
     * squarely in front first, then the middle of the outline. A ray to the middle of the near face goes in
     * through that face; one to the block's middle can cross the edge of the block beside it first.
     */
    private static List<Vec3> aimPoints(ClientLevel level, BlockPos pos, ClipContext.Fluid fluid, Vec3 eye, net.minecraft.core.Direction only) {
        Vec3 mid = aimPoint(level, pos, fluid);
        List<Vec3> out = new ArrayList<>();
        VoxelShape shape = level.getBlockState(pos).getShape(level, pos);
        if (fluid == ClipContext.Fluid.NONE && !shape.isEmpty()) {
            AABB b = shape.bounds().move(pos);
            Vec3 c = b.getCenter();
            double[][] faces = {
                {b.minX, c.y, c.z, -1, 0, 0}, {b.maxX, c.y, c.z, 1, 0, 0},
                {c.x, b.minY, c.z, 0, -1, 0}, {c.x, b.maxY, c.z, 0, 1, 0},
                {c.x, c.y, b.minZ, 0, 0, -1}, {c.x, c.y, b.maxZ, 0, 0, 1}};
            List<double[]> seen = new ArrayList<>();
            for (double[] f : faces) {
                if (only != null && (f[3] != only.getStepX() || f[4] != only.getStepY() || f[5] != only.getStepZ())) continue;
                Vec3 to = eye.subtract(f[0], f[1], f[2]);
                double facing = (to.x * f[3] + to.y * f[4] + to.z * f[5]) / Math.max(to.length(), 1e-6);
                if (facing > 0.05) seen.add(new double[]{f[0], f[1], f[2], facing});
            }
            seen.sort((a, b2) -> Double.compare(b2[3], a[3]));
            for (double[] f : seen) out.add(new Vec3(f[0], f[1], f[2]));
        }
        if (only == null) out.add(mid);
        return out;
    }

    /** The first aim point the ray from this eye meets the target through, or null. */
    private static Vec3 aimFrom(ClientLevel level, LocalPlayer pl, Vec3 eye, BlockPos target, ClipContext.Fluid fluid,
                                net.minecraft.core.Direction face) {
        for (Vec3 a : aimPoints(level, target, fluid, eye, face))
            if (eye.distanceTo(a) <= MAX_DIST && hits(level, pl, eye, a.subtract(eye), target, fluid, face)) return a;
        return null;
    }

    /** The ray meets the target from the eye and from every eye position an inexact arrival could leave us at. */
    private static boolean steady(ClientLevel level, LocalPlayer pl, Vec3 eye, BlockPos target, ClipContext.Fluid fluid,
                                  net.minecraft.core.Direction face) {
        for (double jx = -JITTER_XZ; jx <= JITTER_XZ + 1e-9; jx += JITTER_XZ)
            for (double jz = -JITTER_XZ; jz <= JITTER_XZ + 1e-9; jz += JITTER_XZ)
                for (double jy = -JITTER_Y; jy <= JITTER_Y + 1e-9; jy += JITTER_Y)
                    if (aimFrom(level, pl, eye.add(jx, jy, jz), target, fluid, face) == null) return false;
        return true;
    }

    private static boolean hits(ClientLevel level, LocalPlayer pl, Vec3 eye, Vec3 dir, BlockPos target, ClipContext.Fluid fluid,
                                net.minecraft.core.Direction face) {
        Vec3 end = eye.add(dir.normalize().scale(pl.blockInteractionRange()));
        BlockHitResult r = level.clip(new ClipContext(eye, end, ClipContext.Block.OUTLINE, fluid, pl));
        return r.getType() == HitResult.Type.BLOCK && r.getBlockPos().equals(target)
            && (face == null || r.getDirection() == face);
    }

    /** Spots (feet positions) where the player fits and the ray meets the target, nearest to the player first. */
    static JsonElement viewPoint(JsonObject p) {
        LocalPlayer pl = Observe.requirePlayer();
        ClientLevel level = Minecraft.getInstance().level;
        BlockPos target = Json.reqPos(p);
        ClipContext.Fluid fluid = fluidMode(p);
        net.minecraft.core.Direction face = faceOf(p);
        Vec3 aim = aimPoint(level, target, fluid);
        Vec3 here = pl.position();
        List<Vec3> found = new ArrayList<>();
        for (int dy = -4; dy <= 3; dy++)
            for (double half = 0; half <= 0.5; half += 0.5)
                for (int dx = -3; dx <= 3; dx++)
                    for (int dz = -3; dz <= 3; dz++) {
                        Vec3 feet = new Vec3(target.getX() + dx + 0.5, target.getY() + dy + half, target.getZ() + dz + 0.5);
                        Vec3 eye = feet.add(0, EYE, 0);
                        if (eye.distanceTo(aim) > MAX_DIST) continue;
                        AABB body = new AABB(feet.x - 0.3, feet.y, feet.z - 0.3, feet.x + 0.3, feet.y + 1.8, feet.z + 0.3);
                        if (body.contains(aim) || !level.noCollision(pl, body)) continue;
                        if (aimFrom(level, pl, eye, target, fluid, face) != null && steady(level, pl, eye, target, fluid, face))
                            found.add(feet);
                    }
        found.sort(Comparator.comparingDouble(f -> f.distanceTo(here)));
        JsonObject o = new JsonObject();
        JsonArray a = new JsonArray();
        // limit: the runtime's path planner takes them all and flies to whichever is quickest to reach
        int limit = Math.max(1, Json.optInt(p, "limit", 5));
        for (Vec3 f : found.subList(0, Math.min(limit, found.size()))) a.add(Json.vec(f));
        o.add("feet", a);
        o.add("aim", Json.vec(aim));
        return o;
    }

    /** Face the target and use the held bucket, only if the ray from where the player really is meets it. */
    static JsonElement useItemAt(JsonObject p) {
        Minecraft mc = Minecraft.getInstance();
        LocalPlayer pl = Observe.requirePlayer();
        ClientLevel level = mc.level;
        BlockPos target = Json.reqPos(p);
        ClipContext.Fluid fluid = fluidMode(p);
        net.minecraft.core.Direction face = faceOf(p);
        String held = Json.itemId(pl.getMainHandItem().getItem());
        boolean pour = fluid == ClipContext.Fluid.NONE;
        if (pour ? !held.equals("minecraft:water_bucket") && !held.equals("minecraft:lava_bucket") : !held.equals("minecraft:bucket"))
            throw new RpcException("WRONG_ITEM", "holding " + held + ", need " + (pour ? "a water or lava bucket" : "minecraft:bucket"));
        Vec3 aim = aimFrom(level, pl, pl.getEyePosition(), target, fluid, face);
        if (aim == null) aim = aimPoint(level, target, fluid);
        Actions.face(pl, aim);
        if (!hits(level, pl, pl.getEyePosition(), pl.getViewVector(1.0f), target, fluid, face))
            throw new RpcException("MISAIM", "from here the bucket would not reach exactly " + target.toShortString()
                + (face == null ? "" : " through its " + face.getName() + " face"));
        InteractionResult r = mc.gameMode.useItem(pl, InteractionHand.MAIN_HAND);
        pl.swing(InteractionHand.MAIN_HAND);
        JsonObject o = Actions.ack();
        o.addProperty("result", r.toString());
        o.addProperty("held", Json.itemId(pl.getMainHandItem().getItem()));
        o.addProperty("block", Observe.stateString(level.getBlockState(target)));
        return o;
    }
}

package dev.blockpilot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import fi.dy.masa.litematica.data.DataManager;
import fi.dy.masa.litematica.data.SchematicHolder;
import fi.dy.masa.litematica.schematic.LitematicaSchematic;
import fi.dy.masa.litematica.schematic.placement.SchematicPlacement;
import fi.dy.masa.litematica.schematic.placement.SchematicPlacementManager;
import fi.dy.masa.litematica.schematic.placement.SubRegionPlacement;
import fi.dy.masa.litematica.selection.Box;
import fi.dy.masa.litematica.world.SchematicWorldHandler;
import fi.dy.masa.litematica.world.WorldSchematic;
import fi.dy.masa.malilib.gui.Message;
import fi.dy.masa.malilib.gui.interfaces.IMessageConsumer;
import fi.dy.masa.malilib.util.LayerMode;
import fi.dy.masa.malilib.util.position.LayerRange;
import net.fabricmc.loader.api.FabricLoader;
import net.minecraft.client.Minecraft;
import net.minecraft.client.multiplayer.ClientLevel;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.world.item.Item;
import net.minecraft.world.item.Items;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.Rotation;
import net.minecraft.world.level.block.TrapDoorBlock;
import net.minecraft.world.level.block.state.BlockState;

import java.io.IOException;
import java.nio.file.FileVisitOption;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.stream.Stream;

/** Litematica placements, render layers and our own block-by-block verifier. */
final class LitematicaAdapter {
    private LitematicaAdapter() {}

    private static final IMessageConsumer TO_CHAT_LOG = new IMessageConsumer() {
        public void addMessage(Message.MessageType type, String key, Object... args) {
            BlockPilotMod.CHAT.add("litematica", type + " " + key);
        }
        public void addMessage(Message.MessageType type, int lifeTime, String key, Object... args) {
            addMessage(type, key, args);
        }
    };

    private static void requireLitematica() {
        if (!FabricLoader.getInstance().isModLoaded("litematica")) throw new RpcException("NO_LITEMATICA", "Litematica is not installed");
    }

    private static Path baseDir() {
        return DataManager.getSchematicsBaseDirectory();
    }

    static JsonElement schematics() {
        requireLitematica();
        Path base = baseDir();
        JsonArray arr = new JsonArray();
        try (Stream<Path> s = Files.walk(base, 5, FileVisitOption.FOLLOW_LINKS)) {
            s.filter(f -> f.toString().endsWith(".litematic")).limit(500).forEach(f -> {
                JsonObject o = new JsonObject();
                o.addProperty("file", base.relativize(f).toString().replace('\\', '/'));
                try {
                    o.addProperty("bytes", Files.size(f));
                } catch (IOException ignored) {
                }
                arr.add(o);
            });
        } catch (IOException e) {
            throw new RpcException("IO", e.toString());
        }
        JsonObject out = new JsonObject();
        out.addProperty("base_dir", base.toString());
        out.add("schematics", arr);
        return out;
    }

    static JsonElement placements() {
        requireLitematica();
        SchematicPlacementManager mgr = DataManager.getSchematicPlacementManager();
        SchematicPlacement selected = mgr.getSelectedSchematicPlacement();
        JsonArray arr = new JsonArray();
        for (SchematicPlacement sp : mgr.getAllSchematicsPlacements()) {
            JsonObject o = placementJson(sp);
            o.addProperty("selected", sp == selected);
            arr.add(o);
        }
        return arr;
    }

    static JsonObject placementJson(SchematicPlacement sp) {
        JsonObject o = new JsonObject();
        o.addProperty("name", sp.getName());
        Path f = sp.getSchematicFile();
        o.addProperty("file", f == null ? null : baseDir().relativize(f).toString().replace('\\', '/'));
        o.add("origin", Json.pos(sp.getOrigin()));
        o.addProperty("rotation", sp.getRotation().name().toLowerCase());
        o.addProperty("mirror", sp.getMirror().name().toLowerCase());
        o.addProperty("enabled", sp.isEnabled());
        int[] bb = bounds(sp);
        if (bb != null) {
            o.add("min", Json.pos(new BlockPos(bb[0], bb[1], bb[2])));
            o.add("max", Json.pos(new BlockPos(bb[3], bb[4], bb[5])));
            JsonArray size = new JsonArray();
            size.add(bb[3] - bb[0] + 1);
            size.add(bb[4] - bb[1] + 1);
            size.add(bb[5] - bb[2] + 1);
            o.add("size", size);
        }
        o.addProperty("regions", sp.getSubRegionBoxes(SubRegionPlacement.RequiredEnabled.PLACEMENT_ENABLED).size());
        return o;
    }

    /** min x,y,z, max x,y,z over all enabled sub-regions, or null. */
    private static int[] bounds(SchematicPlacement sp) {
        int[] bb = null;
        for (Box box : sp.getSubRegionBoxes(SubRegionPlacement.RequiredEnabled.PLACEMENT_ENABLED).values()) {
            BlockPos a = box.getPos1(), b = box.getPos2();
            if (a == null || b == null) continue;
            int[] cur = {Math.min(a.getX(), b.getX()), Math.min(a.getY(), b.getY()), Math.min(a.getZ(), b.getZ()),
                         Math.max(a.getX(), b.getX()), Math.max(a.getY(), b.getY()), Math.max(a.getZ(), b.getZ())};
            if (bb == null) bb = cur;
            else for (int i = 0; i < 6; i++) bb[i] = i < 3 ? Math.min(bb[i], cur[i]) : Math.max(bb[i], cur[i]);
        }
        return bb;
    }

    private static SchematicPlacement find(String name) {
        SchematicPlacementManager mgr = DataManager.getSchematicPlacementManager();
        if (name == null) {
            SchematicPlacement sel = mgr.getSelectedSchematicPlacement();
            if (sel == null) throw new RpcException("NO_PLACEMENT", "no placement selected; pass 'name'");
            return sel;
        }
        for (SchematicPlacement sp : mgr.getAllSchematicsPlacements()) if (sp.getName().equals(name)) return sp;
        throw new RpcException("NO_PLACEMENT", "no placement named '" + name + "'");
    }

    static boolean matchesPlacement(JsonObject expected, PrintBounds scope) {
        var placements = DataManager.getSchematicPlacementManager().getAllSchematicsPlacements();
        boolean found = false;
        for (SchematicPlacement sp : placements) {
            if (!sp.isEnabled()) continue;
            int[] box = bounds(sp);
            if (box == null) continue;
            if (sp.getName().equals(Json.optString(expected, "name", null))) {
                JsonObject actual = placementJson(sp);
                if (found || expected.entrySet().stream().anyMatch(e -> !e.getValue().equals(actual.get(e.getKey())))) {
                    return false;
                }
                found = scope.minX() >= box[0] && scope.minY() >= box[1] && scope.minZ() >= box[2]
                        && scope.maxX() <= box[3] && scope.maxY() <= box[4] && scope.maxZ() <= box[5];
            } else if (scope.intersect(box[0], box[1], box[2], box[3], box[4], box[5]) != null) {
                return false;
            }
        }
        return found;
    }

    static boolean projectionChunksLoaded(String name, PrintBounds scope, WorldSchematic schematic) {
        if (schematic == null) return false;
        SchematicPlacement sp = find(name);
        for (Box box : sp.getSubRegionBoxes(SubRegionPlacement.RequiredEnabled.PLACEMENT_ENABLED).values()) {
            BlockPos a = box.getPos1(), b = box.getPos2();
            if (a == null || b == null) continue;
            PrintBounds clip = scope.intersect(
                    Math.min(a.getX(), b.getX()), Math.min(a.getY(), b.getY()), Math.min(a.getZ(), b.getZ()),
                    Math.max(a.getX(), b.getX()), Math.max(a.getY(), b.getY()), Math.max(a.getZ(), b.getZ()));
            if (clip == null) continue;
            for (int cz = clip.minZ() >> 4; cz <= (clip.maxZ() >> 4); cz++) {
                for (int cx = clip.minX() >> 4; cx <= (clip.maxX() >> 4); cx++) {
                    if (!schematic.hasChunk(cx, cz)) return false;
                }
            }
        }
        return true;
    }

    /** Add only the uncounted part of each enabled sub-region. The schematic world has one state per coordinate. */
    private static void addDisjoint(List<int[]> boxes, int[] box) {
        List<int[]> remaining = new ArrayList<>();
        remaining.add(box);
        for (int[] covered : boxes) {
            List<int[]> next = new ArrayList<>();
            for (int[] candidate : remaining) {
                int[] overlap = {Math.max(candidate[0], covered[0]), Math.max(candidate[1], covered[1]),
                        Math.max(candidate[2], covered[2]), Math.min(candidate[3], covered[3]),
                        Math.min(candidate[4], covered[4]), Math.min(candidate[5], covered[5])};
                if (overlap[0] > overlap[3] || overlap[1] > overlap[4] || overlap[2] > overlap[5]) {
                    next.add(candidate);
                    continue;
                }
                for (int axis = 0; axis < 3; axis++) {
                    if (candidate[axis] < overlap[axis]) {
                        int[] before = candidate.clone();
                        before[axis + 3] = overlap[axis] - 1;
                        next.add(before);
                        candidate[axis] = overlap[axis];
                    }
                    if (candidate[axis + 3] > overlap[axis + 3]) {
                        int[] after = candidate.clone();
                        after[axis] = overlap[axis + 3] + 1;
                        next.add(after);
                        candidate[axis + 3] = overlap[axis + 3];
                    }
                }
            }
            remaining = next;
            if (remaining.isEmpty()) return;
        }
        boxes.addAll(remaining);
    }

    static JsonElement place(JsonObject p) {
        requireLitematica();
        Path base = baseDir().toAbsolutePath().normalize();
        Path file = base.resolve(Json.reqString(p, "file")).normalize();
        if (!file.startsWith(base)) throw new RpcException("BAD_PARAMS", "file must be inside the schematics folder");
        if (!Files.isRegularFile(file)) throw new RpcException("NOT_FOUND", "no such schematic: " + base.relativize(file));
        LitematicaSchematic schem = SchematicHolder.getInstance().getOrLoad(file);
        if (schem == null) throw new RpcException("LOAD_FAILED", "Litematica could not read " + file.getFileName());

        String fileName = file.getFileName().toString();
        String name = Json.optString(p, "name", fileName.substring(0, fileName.length() - ".litematic".length()));
        SchematicPlacementManager mgr = DataManager.getSchematicPlacementManager();
        if (Json.optBool(p, "replace", true)) {
            for (SchematicPlacement old : new ArrayList<>(mgr.getAllSchematicsPlacements())) {
                if (old.getName().equals(name)) mgr.removeSchematicPlacement(old, false);
            }
        }
        SchematicPlacement sp = SchematicPlacement.createFor(schem, Json.reqPos(p), name, true, true);
        mgr.addSchematicPlacement(sp, false);
        Rotation rot = parseRotation(Json.optString(p, "rotation", "none"));
        if (rot != Rotation.NONE) sp.setRotation(rot, TO_CHAT_LOG);
        mgr.setSelectedSchematicPlacement(sp);
        return placementJson(sp);
    }

    private static Rotation parseRotation(String s) {
        return switch (s.toLowerCase()) {
            case "none", "0" -> Rotation.NONE;
            case "cw90", "clockwise_90", "90" -> Rotation.CLOCKWISE_90;
            case "cw180", "clockwise_180", "180" -> Rotation.CLOCKWISE_180;
            case "ccw90", "counterclockwise_90", "270" -> Rotation.COUNTERCLOCKWISE_90;
            default -> throw new RpcException("BAD_PARAMS", "rotation must be none/cw90/cw180/ccw90");
        };
    }

    static JsonElement remove(JsonObject p) {
        requireLitematica();
        SchematicPlacement sp = find(Json.reqString(p, "name"));
        DataManager.getSchematicPlacementManager().removeSchematicPlacement(sp, false);
        return Actions.ack();
    }

    static JsonElement select(JsonObject p) {
        requireLitematica();
        SchematicPlacement sp = find(Json.reqString(p, "name"));
        DataManager.getSchematicPlacementManager().setSelectedSchematicPlacement(sp);
        return placementJson(sp);
    }

    /** mode: all | single (y) | range (min,max). Axis defaults to y. */
    static JsonElement layer(JsonObject p) {
        requireLitematica();
        LayerRange range = DataManager.getRenderLayerRange();
        String mode = Json.optString(p, "mode", "all").toLowerCase();
        range.setAxis(Direction.Axis.byName(Json.optString(p, "axis", "y")));
        switch (mode) {
            case "all" -> range.setLayerMode(LayerMode.ALL);
            case "single" -> {
                range.setLayerMode(LayerMode.SINGLE_LAYER);
                range.setLayerSingle(Json.reqInt(p, "value"));
            }
            case "range" -> {
                range.setLayerMode(LayerMode.LAYER_RANGE);
                range.setLayerRangeMin(Json.reqInt(p, "min"));
                range.setLayerRangeMax(Json.reqInt(p, "max"));
            }
            default -> throw new RpcException("BAD_PARAMS", "mode must be all/single/range");
        }
        JsonObject o = new JsonObject();
        o.addProperty("mode", range.getLayerMode().name().toLowerCase());
        o.addProperty("axis", range.getAxis().getName());
        return o;
    }

    /**
     * Compare the schematic world against the client world inside the placement (optionally clipped
     * to y_min..y_max or a box). Positions in chunks that either world has not loaded count as "unloaded".
     */
    static JsonElement verify(JsonObject p) {
        requireLitematica();
        Minecraft mc = Minecraft.getInstance();
        ClientLevel level = mc.level;
        WorldSchematic schemWorld = SchematicWorldHandler.getSchematicWorld();
        if (level == null || schemWorld == null) throw new RpcException("NOT_IN_WORLD", "world or schematic world missing");
        SchematicPlacement sp = find(Json.optString(p, "name", null));
        int[] clip = {Integer.MIN_VALUE, Json.optInt(p, "y_min", Integer.MIN_VALUE), Integer.MIN_VALUE,
                      Integer.MAX_VALUE, Json.optInt(p, "y_max", Integer.MAX_VALUE), Integer.MAX_VALUE};
        if (p.has("x1")) {
            clip[0] = Math.min(Json.reqInt(p, "x1"), Json.reqInt(p, "x2"));
            clip[3] = Math.max(Json.reqInt(p, "x1"), Json.reqInt(p, "x2"));
            clip[2] = Math.min(Json.reqInt(p, "z1"), Json.reqInt(p, "z2"));
            clip[5] = Math.max(Json.reqInt(p, "z1"), Json.reqInt(p, "z2"));
        }
        if (p.has("placement_identity")) {
            int[] placementBox = bounds(sp);
            if (placementBox == null) throw new RpcException("BUILD_CHANGED", "the placement is empty");
            PrintBounds scope = new PrintBounds(clip[0], Math.max(clip[1], placementBox[1]), clip[2],
                    clip[3], Math.min(clip[4], placementBox[4]), clip[5]);
            if (!matchesPlacement(p.getAsJsonObject("placement_identity"), scope)) {
                throw new RpcException("BUILD_CHANGED", "the verification range no longer matches the enabled placement");
            }
        }
        int sampleLimit = Json.optInt(p, "samples", 10);
        boolean countExtra = Json.optBool(p, "count_extra", true);
        boolean buildStates = Json.optBool(p, "build_states", false);
        boolean expectedCounts = Json.optBool(p, "expected_counts", false);
        boolean checkMargin = p.has("x1") && Json.optBool(p, "check_margin", false);
        int unloadedMargin = checkMargin ? PrinterScope.unloadedMargin(level, clip[0], clip[3], clip[2], clip[5]) : 0;
        // Properties that the world may legitimately disagree on (driven by redstone / server sync),
        // e.g. "powered": a same-block difference only in these counts as correct.
        java.util.Set<String> ignoreProps = new java.util.HashSet<>();
        if (p.has("ignore_props")) for (JsonElement e : p.getAsJsonArray("ignore_props")) ignoreProps.add(e.getAsString());
        // defer: what the printer cannot do (fluids not there yet, waterlogging, composter levels) is left for a
        // later stage and counted apart, so a layer is not "unfinished" and nothing is broken over it.
        boolean defer = Json.optBool(p, "defer", false);
        java.util.Set<String> withWater = new java.util.HashSet<>(ignoreProps);
        withWater.add("waterlogged");
        java.util.Set<String> withLevel = new java.util.HashSet<>(ignoreProps);
        withLevel.add("level");
        long deferredFluid = 0, deferredWaterlog = 0, deferredComposter = 0, deferredStaged = 0;
        // exclude: block ids held back for a later build stage (e.g. power sources): not yet placed = deferred.
        java.util.Set<String> exclude = new java.util.HashSet<>();
        if (p.has("exclude")) for (JsonElement e : p.getAsJsonArray("exclude")) exclude.add(e.getAsString());
        // fluids: the water stage. Missing water sources become work (placed as ice that the printer breaks,
        // so they need ice); flowing water and lava stay deferred.
        boolean fluids = Json.optBool(p, "fluids", false);
        JsonArray sDeferred = new JsonArray();

        long checked = 0, correct = 0, missing = 0, wrongState = 0, wrongBlock = 0, extra = 0, unloaded = 0;
        Map<String, Integer> needed = new TreeMap<>();
        Map<String, Integer> unplaceable = new TreeMap<>();
        Map<Integer, Integer> todoByY = new TreeMap<>();
        Map<Integer, Integer> expectedByY = new TreeMap<>();
        JsonArray sMissing = new JsonArray(), sWrong = new JsonArray(), sExtra = new JsonArray();
        List<int[]> boxes = new ArrayList<>();
        for (Box box : sp.getSubRegionBoxes(SubRegionPlacement.RequiredEnabled.PLACEMENT_ENABLED).values()) {
            BlockPos a = box.getPos1(), b = box.getPos2();
            if (a == null || b == null) continue;
            int[] c = {Math.max(clip[0], Math.min(a.getX(), b.getX())), Math.max(clip[1], Math.min(a.getY(), b.getY())),
                       Math.max(clip[2], Math.min(a.getZ(), b.getZ())), Math.min(clip[3], Math.max(a.getX(), b.getX())),
                       Math.min(clip[4], Math.max(a.getY(), b.getY())), Math.min(clip[5], Math.max(a.getZ(), b.getZ()))};
            if (c[0] > c[3] || c[1] > c[4] || c[2] > c[5]) continue;
            addDisjoint(boxes, c);
        }
        long volume = 0;
        for (int[] c : boxes) volume += (long) (c[3] - c[0] + 1) * (c[4] - c[1] + 1) * (c[5] - c[2] + 1);
        if (volume > BlockPilotMod.config.maxVerifyVolume) {
            throw new RpcException("TOO_LARGE", volume + " blocks; clip with y_min/y_max (max " + BlockPilotMod.config.maxVerifyVolume + ")");
        }

        BlockPos.MutableBlockPos m = new BlockPos.MutableBlockPos();
        for (int[] c : boxes) {
            for (int y = c[1]; y <= c[4]; y++)
                for (int z = c[2]; z <= c[5]; z++)
                    for (int x = c[0]; x <= c[3]; x++) {
                        checked++;
                        if (!level.hasChunk(x >> 4, z >> 4) || !schemWorld.hasChunk(x >> 4, z >> 4)) {
                            unloaded++;
                            continue;
                        }
                        m.set(x, y, z);
                        BlockState want = schemWorld.getBlockState(m);
                        BlockState have = level.getBlockState(m);
                        if (expectedCounts && !want.isAir()) expectedByY.merge(y, 1, Integer::sum);
                        if (want == have) {
                            correct++;
                            continue;
                        }
                        if (want.isAir()) {
                            if (have.isAir()) {
                                correct++;
                            } else {
                                extra++;
                                if (countExtra) todoByY.merge(y, 1, Integer::sum);
                                if (sExtra.size() < sampleLimit) sExtra.add(sample(x, y, z, null, have));
                            }
                            continue;
                        }
                        if (buildStates && have.getBlock() == want.getBlock()
                                && (want.is(Blocks.SCAFFOLDING) || (want.getBlock() instanceof TrapDoorBlock
                                && want.getValue(TrapDoorBlock.FACING) == have.getValue(TrapDoorBlock.FACING)))) {
                            correct++;
                            continue;
                        }
                        if (have.getBlock() == want.getBlock() && !ignoreProps.isEmpty() && sameExcept(want, have, ignoreProps)) {
                            correct++;
                            continue;
                        }
                        if (!exclude.isEmpty() && (have.isAir() || have.canBeReplaced())
                                && exclude.contains(Json.blockId(want.getBlock()))) {
                            deferredStaged++;
                            continue;
                        }
                        if (defer) {
                            boolean fluid = want.getBlock() instanceof net.minecraft.world.level.block.LiquidBlock
                                || want.getBlock() == net.minecraft.world.level.block.Blocks.BUBBLE_COLUMN;
                            boolean waterSource = want.getBlock() == net.minecraft.world.level.block.Blocks.WATER
                                && want.getFluidState().isSource();
                            String kind = null;
                            if (fluid && have.getBlock() == want.getBlock() && !(fluids && waterSource && !have.getFluidState().isSource())) {
                                correct++;          // flowing levels settle by themselves
                                continue;
                            }
                            if (fluids && waterSource && (have.isAir() || have.canBeReplaced()
                                    || have.getBlock() == net.minecraft.world.level.block.Blocks.ICE)) {
                                todoByY.merge(y, 1, Integer::sum);
                                missing++;
                                needed.merge("minecraft:ice", 1, Integer::sum);
                                if (sMissing.size() < sampleLimit) sMissing.add(sample(x, y, z, want, have));
                                continue;
                            }
                            // a cauldron the schematic wants full (lava): its item places it empty, filled later
                            boolean emptyCauldron = have.getBlock() == net.minecraft.world.level.block.Blocks.CAULDRON
                                && want.getBlock() instanceof net.minecraft.world.level.block.AbstractCauldronBlock;
                            if (emptyCauldron || fluid && (have.isAir() || have.canBeReplaced()
                                    || have.getBlock() == net.minecraft.world.level.block.Blocks.ICE)) kind = "fluid";
                            else if (have.getBlock() == want.getBlock() && sameExcept(want, have, withWater)) kind = "waterlog";
                            else if (want.getBlock() == net.minecraft.world.level.block.Blocks.COMPOSTER
                                     && have.getBlock() == want.getBlock() && sameExcept(want, have, withLevel)) kind = "composter";
                            if (kind != null) {
                                switch (kind) {
                                    case "fluid" -> deferredFluid++;
                                    case "waterlog" -> deferredWaterlog++;
                                    default -> deferredComposter++;
                                }
                                if (sDeferred.size() < sampleLimit) sDeferred.add(sample(x, y, z, want, have));
                                continue;
                            }
                        }
                        todoByY.merge(y, 1, Integer::sum);
                        if (have.getBlock() == want.getBlock()) {
                            wrongState++;
                            if (sWrong.size() < sampleLimit) sWrong.add(sample(x, y, z, want, have));
                            continue;
                        }
                        Item item = want.getBlock().asItem();
                        if (have.isAir() || have.canBeReplaced()) {
                            missing++;
                            if (sMissing.size() < sampleLimit) sMissing.add(sample(x, y, z, want, null));
                        } else {
                            wrongBlock++;
                            if (sWrong.size() < sampleLimit) sWrong.add(sample(x, y, z, want, have));
                        }
                        if (item == Items.AIR) unplaceable.merge(Observe.stateString(want.getBlock().defaultBlockState()), 1, Integer::sum);
                        else needed.merge(Json.itemId(item), 1, Integer::sum);
                    }
        }

        JsonObject o = new JsonObject();
        o.addProperty("placement", sp.getName());
        o.addProperty("checked", checked);
        o.addProperty("correct", correct);
        o.addProperty("missing", missing);
        o.addProperty("wrong_state", wrongState);
        o.addProperty("wrong_block", wrongBlock);
        o.addProperty("extra", extra);
        o.addProperty("unloaded", unloaded);
        if (checkMargin) o.addProperty("unloaded_margin", unloadedMargin);
        o.addProperty("complete", missing + wrongState + wrongBlock + (countExtra ? extra : 0) == 0
                && unloaded == 0 && unloadedMargin == 0);
        if (expectedCounts) {
            JsonObject counts = new JsonObject();
            expectedByY.forEach((y, n) -> counts.addProperty(y.toString(), n));
            o.add("expected_by_y", counts);
        }
        JsonObject n = new JsonObject();
        needed.forEach(n::addProperty);
        o.add("needed_items", n);
        JsonObject u = new JsonObject();
        unplaceable.forEach(u::addProperty);
        o.add("unplaceable", u);
        JsonArray layers = new JsonArray();
        todoByY.forEach((y, cnt) -> {
            if (layers.size() >= 64) return;
            JsonArray e = new JsonArray();
            e.add(y);
            e.add(cnt);
            layers.add(e);
        });
        o.add("todo_by_y", layers);
        if (defer) {
            JsonObject d = new JsonObject();
            d.addProperty("fluid", deferredFluid);
            d.addProperty("waterlog", deferredWaterlog);
            d.addProperty("composter", deferredComposter);
            if (!exclude.isEmpty()) d.addProperty("staged", deferredStaged);
            o.add("deferred", d);
        }
        JsonObject samples = new JsonObject();
        samples.add("missing", sMissing);
        samples.add("wrong", sWrong);
        samples.add("extra", sExtra);
        if (defer) samples.add("deferred", sDeferred);
        o.add("samples", samples);
        return o;
    }

    /**
     * What the schematics expect in a box (all enabled placements, as Litematica renders them),
     * palette-encoded like {@code blocks}. Unloaded schematic chunks show as "?unloaded".
     */
    static JsonElement expected(JsonObject p) {
        requireLitematica();
        WorldSchematic schemWorld = SchematicWorldHandler.getSchematicWorld();
        if (schemWorld == null) throw new RpcException("NOT_IN_WORLD", "schematic world missing");
        int x1 = Json.reqInt(p, "x1"), y1 = Json.reqInt(p, "y1"), z1 = Json.reqInt(p, "z1");
        int x2 = Json.reqInt(p, "x2"), y2 = Json.reqInt(p, "y2"), z2 = Json.reqInt(p, "z2");
        int minX = Math.min(x1, x2), minY = Math.min(y1, y2), minZ = Math.min(z1, z2);
        int maxX = Math.max(x1, x2), maxY = Math.max(y1, y2), maxZ = Math.max(z1, z2);
        long vol = (long) (maxX - minX + 1) * (maxY - minY + 1) * (maxZ - minZ + 1);
        if (vol > BlockPilotMod.config.maxBlocksPerQuery) throw new RpcException("TOO_LARGE", vol + " blocks");
        java.util.Map<String, Integer> palette = new java.util.LinkedHashMap<>();
        JsonArray data = new JsonArray();
        BlockPos.MutableBlockPos m = new BlockPos.MutableBlockPos();
        for (int y = minY; y <= maxY; y++)
            for (int z = minZ; z <= maxZ; z++)
                for (int x = minX; x <= maxX; x++) {
                    m.set(x, y, z);
                    String key = schemWorld.hasChunk(x >> 4, z >> 4) ? Observe.stateString(schemWorld.getBlockState(m)) : "?unloaded";
                    data.add(palette.computeIfAbsent(key, k -> palette.size()));
                }
        JsonObject o = new JsonObject();
        JsonArray pal = new JsonArray();
        palette.keySet().forEach(pal::add);
        o.add("min", Json.pos(new BlockPos(minX, minY, minZ)));
        o.add("max", Json.pos(new BlockPos(maxX, maxY, maxZ)));
        o.add("palette", pal);
        o.add("data", data);
        o.addProperty("order", "y,z,x ascending");
        return o;
    }

    private static boolean sameExcept(BlockState a, BlockState b, java.util.Set<String> ignored) {
        for (net.minecraft.world.level.block.state.properties.Property<?> prop : a.getProperties()) {
            if (ignored.contains(prop.getName())) continue;
            if (!a.getValue(prop).equals(b.getValue(prop))) return false;
        }
        return true;
    }

    private static JsonArray sample(int x, int y, int z, BlockState want, BlockState have) {
        JsonArray a = new JsonArray();
        a.add(x);
        a.add(y);
        a.add(z);
        a.add(want == null ? "air" : Observe.stateString(want));
        a.add(have == null ? "air" : Observe.stateString(have));
        return a;
    }
}

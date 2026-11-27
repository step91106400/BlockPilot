package dev.blockpilot.bridge;

/** Inclusive block coordinates. The scope filters the intended block, not the face clicked to place it. */
public record PrintBounds(int minX, int minY, int minZ, int maxX, int maxY, int maxZ) {
    public PrintBounds {
        if (minX > maxX || minY > maxY || minZ > maxZ) {
            throw new IllegalArgumentException("empty printer bounds");
        }
    }

    public boolean contains(int x, int y, int z) {
        return x >= minX && x <= maxX && y >= minY && y <= maxY && z >= minZ && z <= maxZ;
    }

    public PrintBounds intersect(int x1, int y1, int z1, int x2, int y2, int z2) {
        x1 = Math.max(minX, x1);
        y1 = Math.max(minY, y1);
        z1 = Math.max(minZ, z1);
        x2 = Math.min(maxX, x2);
        y2 = Math.min(maxY, y2);
        z2 = Math.min(maxZ, z2);
        return x1 <= x2 && y1 <= y2 && z1 <= z2 ? new PrintBounds(x1, y1, z1, x2, y2, z2) : null;
    }
}

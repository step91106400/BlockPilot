package dev.blockpilot.bridge;

/** An expected failure reported to the caller as {"ok":false,"error":{"code","message"}}. */
public final class RpcException extends RuntimeException {
    public final String code;

    public RpcException(String code, String message) {
        super(message);
        this.code = code;
    }
}

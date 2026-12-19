package com.materialflow.gateway.filter;

import java.nio.charset.StandardCharsets;
import java.util.Set;
import java.util.UUID;
import org.springframework.cloud.gateway.filter.GatewayFilterChain;
import org.springframework.cloud.gateway.filter.GlobalFilter;
import org.springframework.cloud.gateway.filter.ratelimit.RedisRateLimiter;
import org.springframework.core.Ordered;
import org.springframework.http.HttpMethod;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ServerWebExchange;
import reactor.core.publisher.Mono;

/** Require the token decision from RequestRateLimiter before proxying a write. */
@Component
public final class ConfirmedWriteFilter implements GlobalFilter, Ordered {
    private static final Set<HttpMethod> WRITES = Set.of(
            HttpMethod.POST, HttpMethod.PUT, HttpMethod.PATCH, HttpMethod.DELETE);

    @Override
    public int getOrder() {
        // After the route's default filters, before RouteToRequestUrlFilter (10000).
        return 9000;
    }

    @Override
    public Mono<Void> filter(ServerWebExchange exchange, GatewayFilterChain chain) {
        if (!WRITES.contains(exchange.getRequest().getMethod()) || confirmed(exchange)) {
            return chain.filter(exchange);
        }
        var response = exchange.getResponse();
        response.setStatusCode(HttpStatus.SERVICE_UNAVAILABLE);
        response.getHeaders().setContentType(MediaType.APPLICATION_JSON);
        String id = exchange.getRequest().getHeaders().getFirst("X-Request-Id");
        if (id == null || !id.matches("[a-zA-Z0-9_.:-]{1,64}")) {
            id = UUID.randomUUID().toString();
            response.getHeaders().set("X-Request-Id", id);
        }
        byte[] body = ("{\"error_code\":\"SHARED_RATE_LIMITER_UNAVAILABLE\","
                + "\"message\":\"Write protection is temporarily unavailable\","
                + "\"traceId\":\"" + id + "\"}").getBytes(StandardCharsets.UTF_8);
        return response.writeWith(Mono.just(response.bufferFactory().wrap(body)));
    }

    private static boolean confirmed(ServerWebExchange exchange) {
        // This response header is emitted inside the gateway. The downstream
        // service has not been contacted. Never consult a caller-supplied value.
        var values = exchange.getResponse().getHeaders().get(RedisRateLimiter.REMAINING_HEADER);
        if (values == null || values.size() != 1) {
            return false;
        }
        try {
            // RedisRateLimiter reports -1 on its error fallback. Zero means
            // this request successfully spent the last available token.
            return Long.parseLong(values.getFirst()) >= 0;
        } catch (NumberFormatException malformed) {
            return false;
        }
    }
}

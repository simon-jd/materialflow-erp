package com.materialflow.gateway.filter;

import java.util.UUID;
import org.springframework.core.Ordered;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ServerWebExchange;
import org.springframework.cloud.gateway.filter.GatewayFilterChain;
import org.springframework.cloud.gateway.filter.GlobalFilter;
import reactor.core.publisher.Mono;

@Component
public class RequestProtectionFilter implements GlobalFilter, Ordered {
    @Override
    public Mono<Void> filter(ServerWebExchange exchange, GatewayFilterChain chain) {
        String supplied = exchange.getRequest().getHeaders().getFirst("X-Request-Id");
        String requestId = supplied == null || supplied.isBlank() || supplied.length() > 64
                ? UUID.randomUUID().toString() : supplied;
        String generatedTraceParent = "00-" + UUID.randomUUID().toString().replace("-", "")
                + "-0000000000000001-01";
        exchange.getResponse().getHeaders().set("X-Request-Id", requestId);
        exchange.getResponse().getHeaders().set("X-Content-Type-Options", "nosniff");
        exchange.getResponse().getHeaders().set("Referrer-Policy", "no-referrer");
        exchange.getResponse().getHeaders().set("Cache-Control", "no-store");
        ServerWebExchange enriched = exchange.mutate().request(request -> request.headers(headers -> {
            headers.set("X-Request-Id", requestId);
            headers.set("traceparent", headers.getFirst("traceparent") == null
                    ? generatedTraceParent
                    : headers.getFirst("traceparent"));
        })).build();
        return chain.filter(enriched);
    }

    @Override
    public int getOrder() {
        return Ordered.HIGHEST_PRECEDENCE + 20;
    }
}

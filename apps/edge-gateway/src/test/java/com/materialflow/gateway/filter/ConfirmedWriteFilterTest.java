package com.materialflow.gateway.filter;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.http.HttpStatus;
import org.springframework.http.HttpMethod;
import org.springframework.mock.http.server.reactive.MockServerHttpRequest;
import org.springframework.mock.web.server.MockServerWebExchange;
import reactor.core.publisher.Mono;

class ConfirmedWriteFilterTest {
    @Test
    void rejectsFallbackEvenIfTheCallerSuppliesAQuota() {
        for (HttpMethod method : new HttpMethod[]{HttpMethod.POST, HttpMethod.PUT,
                HttpMethod.PATCH, HttpMethod.DELETE}) {
            for (String value : new String[]{null, "-1", "invalid", "-2", "12.3"}) {
                var exchange = MockServerWebExchange.from(MockServerHttpRequest.method(method, "/api/v1/orders")
                        .header("X-RateLimit-Remaining", "99").header("X-Request-Id", "probe").build());
                if (value != null) {
                    exchange.getResponse().getHeaders().add("X-RateLimit-Remaining", value);
                }
                new ConfirmedWriteFilter().filter(exchange, e -> Mono.error(new AssertionError("sent"))).block();
                assertThat(exchange.getResponse().getStatusCode()).isEqualTo(HttpStatus.SERVICE_UNAVAILABLE);
                assertThat(exchange.getResponse().getBodyAsString().block())
                        .contains("SHARED_RATE_LIMITER_UNAVAILABLE", "probe");
            }
        }
    }

    @ParameterizedTest
    @ValueSource(strings={"0","1","99"})
    void forwardsOneConfirmedWrite(String remaining) {
        var exchange = MockServerWebExchange.from(MockServerHttpRequest.post("/api/v1/orders").build());
        exchange.getResponse().getHeaders().add("X-RateLimit-Remaining", remaining);
        var calls = new AtomicInteger();
        new ConfirmedWriteFilter().filter(exchange, e -> Mono.fromRunnable(calls::incrementAndGet)).block();
        assertThat(calls.get()).isOne();
    }

    @Test
    void keepsReadPolicyAndRejectsAmbiguousWriteHeaders() {
        var read = MockServerWebExchange.from(MockServerHttpRequest.get("/api/v1/orders").build());
        var calls = new AtomicInteger();
        new ConfirmedWriteFilter().filter(read, e -> Mono.fromRunnable(calls::incrementAndGet)).block();
        assertThat(calls.get()).isOne();
        var write = MockServerWebExchange.from(MockServerHttpRequest.post("/api/v1/orders").build());
        write.getResponse().getHeaders().add("X-RateLimit-Remaining","0");
        write.getResponse().getHeaders().add("X-RateLimit-Remaining","-1");
        new ConfirmedWriteFilter().filter(write, e -> Mono.error(new AssertionError("sent"))).block();
        assertThat(write.getResponse().getStatusCode()).isEqualTo(HttpStatus.SERVICE_UNAVAILABLE);
    }
}

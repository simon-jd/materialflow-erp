package com.materialflow.gateway.config;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.Mockito.mock;

import com.materialflow.gateway.config.PlannedHandoffConfiguration.HandoffTemplate;
import io.lettuce.core.RedisReadOnlyException;
import java.util.List;
import java.util.function.Supplier;
import org.junit.jupiter.api.Test;
import org.springframework.data.redis.RedisSystemException;
import org.springframework.data.redis.connection.ReactiveRedisConnectionFactory;
import org.springframework.data.redis.core.ReactiveStringRedisTemplate;
import org.springframework.data.redis.core.script.RedisScript;
import reactor.core.publisher.Flux;

class PlannedHandoffTest {
    private static final RedisScript<Long> SCRIPT = RedisScript.of("return 1", Long.class);
    private static final List<String> KEYS = List.of("tokens", "timestamp");
    private static final List<String> ARGS = List.of("50", "100", "", "1");

    static final class Member extends ReactiveStringRedisTemplate {
        int attempts;
        Supplier<Flux<Long>> response = () -> Flux.just(1L);
        Member() {
            super(mock(ReactiveRedisConnectionFactory.class));
        }

        @Override
        @SuppressWarnings("unchecked")
        public <T> Flux<T> execute(RedisScript<T> script, List<String> keys, List<?> args) {
            assertThat(script).isSameAs(SCRIPT);
            assertThat(keys).isEqualTo(KEYS);
            assertThat(args).isEqualTo(ARGS);
            attempts++;
            return (Flux<T>) response.get();
        }
    }

    private final Member first = new Member();
    private final Member second = new Member();
    private final HandoffTemplate template = new HandoffTemplate(first, second);

    private Long charge() {
        return template.execute(SCRIPT, KEYS, ARGS).single().block();
    }

    private static Flux<Long> readOnly() {
        return Flux.error(new RedisSystemException("command rejected", new RedisReadOnlyException("READONLY")));
    }

    @Test
    void switchesOnExplicitRejectionAndCanSwitchBack() {
        first.response = PlannedHandoffTest::readOnly;
        assertThat(charge()).isEqualTo(1);
        second.response = () -> Flux.just(0L);
        assertThat(charge()).isZero();
        assertThat(first.attempts).isOne();
        assertThat(second.attempts).isEqualTo(2);
        first.response = () -> Flux.just(1L);
        second.response = PlannedHandoffTest::readOnly;
        assertThat(charge()).isOne();
        assertThat(charge()).isOne();
        assertThat(first.attempts).isEqualTo(3);
        assertThat(second.attempts).isEqualTo(3);
    }

    @Test
    void bothReadOnlyCannotLoopOrPinAnUnconfirmedMember() {
        first.response = PlannedHandoffTest::readOnly;
        second.response = PlannedHandoffTest::readOnly;
        assertThatThrownBy(this::charge).isInstanceOf(RedisSystemException.class);
        first.response = () -> Flux.just(1L);
        assertThat(charge()).isOne();
        assertThat(first.attempts).isEqualTo(2);
        assertThat(second.attempts).isOne();
    }

    @Test
    void connectionErrorsAndTimeoutsNeverReplay() {
        first.response = () -> Flux.error(new IllegalStateException("lost connection"));
        assertThatThrownBy(this::charge).isInstanceOf(IllegalStateException.class);
        first.response = Flux::never;
        assertThatThrownBy(this::charge).hasRootCauseInstanceOf(java.util.concurrent.TimeoutException.class);
        assertThat(first.attempts).isEqualTo(2);
        assertThat(second.attempts).isZero();
    }
}

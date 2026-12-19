package com.materialflow.gateway.config;

import io.lettuce.core.RedisReadOnlyException;
import java.time.Duration;
import java.util.List;
import java.util.concurrent.atomic.AtomicReference;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.cloud.gateway.filter.ratelimit.RedisRateLimiter;
import org.springframework.cloud.gateway.support.ConfigurationService;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.data.redis.connection.RedisStandaloneConfiguration;
import org.springframework.data.redis.connection.lettuce.LettuceConnectionFactory;
import org.springframework.data.redis.core.ReactiveStringRedisTemplate;
import org.springframework.data.redis.core.script.RedisScript;
import reactor.core.publisher.Flux;

/** Optional second address in the SAME replication group. Redis owns promotion. */
@Configuration(proxyBeanMethods = false)
@ConditionalOnProperty("materialflow.gateway.rate-limit-peer")
class PlannedHandoffConfiguration {
    // Wrap the connection so that Boot still owns the original connection factory.
    record Peer(LettuceConnectionFactory factory) implements AutoCloseable {
        @Override
        public void close() {
            factory.destroy();
        }
    }

    @Bean(destroyMethod = "close")
    Peer rateLimitPeer(LettuceConnectionFactory primary,
                       @Value("${materialflow.gateway.rate-limit-peer}") String host) {
        var source = primary.getStandaloneConfiguration();
        if (primary.isClusterAware() || primary.isRedisSentinelAware() || source == null
                || host.isBlank() || host.equalsIgnoreCase(source.getHostName())) {
            throw new IllegalArgumentException("Expected two distinct standalone Redis members");
        }
        var config = new RedisStandaloneConfiguration(host, source.getPort());
        config.setDatabase(source.getDatabase());
        config.setUsername(source.getUsername());
        config.setPassword(source.getPassword());
        var factory = new LettuceConnectionFactory(config, primary.getClientConfiguration());
        factory.afterPropertiesSet();
        return new Peer(factory);
    }

    @Bean
    RedisRateLimiter redisRateLimiter(ReactiveStringRedisTemplate primary, Peer peer,
            @Qualifier("redisRequestRateLimiterScript") RedisScript<List<Long>> script,
            ConfigurationService configuration) {
        var secondary = new ReactiveStringRedisTemplate(peer.factory());
        return new RedisRateLimiter(new HandoffTemplate(primary, secondary), script, configuration);
    }

    /** Used only by Gateway's token script. A quota denial is a valid decision. */
    static final class HandoffTemplate extends ReactiveStringRedisTemplate {
        private final ReactiveStringRedisTemplate primary;
        private final ReactiveStringRedisTemplate peer;
        private final AtomicReference<ReactiveStringRedisTemplate> active;

        HandoffTemplate(ReactiveStringRedisTemplate primary, ReactiveStringRedisTemplate peer) {
            super(primary.getConnectionFactory());
            this.primary = primary;
            this.peer = peer;
            this.active = new AtomicReference<>(primary);
        }

        @Override
        public <T> Flux<T> execute(RedisScript<T> script, List<String> keys, List<?> args) {
            return Flux.defer(() -> {
                var current = active.get();
                var other = current == primary ? peer : primary;
                return current.execute(script, keys, args)
                        .onErrorResume(HandoffTemplate::readOnly, failure ->
                                other.execute(script, keys, args)
                                        .doOnNext(v -> active.compareAndSet(current, other)));
            }).timeout(Duration.ofMillis(250));
        }

        // READONLY is an explicit rejection of this write by a replica.
        // A lost response could mean a committed debit. Never replay it.
        private static boolean readOnly(Throwable error) {
            for (Throwable cause = error; cause != null; cause = cause.getCause()) {
                if (cause instanceof RedisReadOnlyException) {
                    return true;
                }
            }
            return false;
        }
    }
}

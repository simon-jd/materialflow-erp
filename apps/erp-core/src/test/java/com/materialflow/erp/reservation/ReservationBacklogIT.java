package com.materialflow.erp.reservation;

import static org.assertj.core.api.Assertions.assertThat;

import com.materialflow.erp.common.BusinessException;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.sql.Timestamp;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.time.ZoneId;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import org.aopalliance.intercept.MethodInterceptor;
import org.junit.jupiter.api.MethodOrderer;
import org.junit.jupiter.api.Order;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.TestMethodOrder;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.springframework.aop.framework.ProxyFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.convert.DurationStyle;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.core.env.Environment;
import org.springframework.core.io.ClassPathResource;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.scheduling.concurrent.ThreadPoolTaskScheduler;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.databind.ObjectMapper;

/** Opt-in comparison. Each expire invocation crosses the real Spring transaction boundary. */
@EnabledIfEnvironmentVariable(named = "MF_BACKLOG_PORT", matches = "271[0-9]{2}")
@SpringBootTest(properties = {
    "materialflow.reservation.expiry-enabled=false",
    "materialflow.kafka.consumer.enabled=false",
    "spring.datasource.hikari.maximum-pool-size=3",
    "management.tracing.sampling.probability=0",
    "management.tracing.export.enabled=false",
    "logging.level.com.materialflow.erp.reservation.ReservationExpiryScheduler=ERROR"
})
@TestMethodOrder(MethodOrderer.OrderAnnotation.class)
class ReservationBacklogIT {
    private static final String SCHEMA = "backlog_" + UUID.randomUUID().toString().replace("-", "");
    private static final Instant EPOCH = Instant.parse("2026-11-24T23:41:00Z");
    private static final int BAD = 14;

    @DynamicPropertySource
    static void properties(DynamicPropertyRegistry registry) {
        registry.add("spring.datasource.url", () -> "jdbc:postgresql://127.0.0.1:"
                + System.getenv("MF_BACKLOG_PORT") + "/pv2_expiry?currentSchema=" + SCHEMA);
        registry.add("spring.datasource.username", () -> "pv2");
        registry.add("spring.datasource.password", () -> System.getenv("MF_BACKLOG_PASSWORD"));
        registry.add("spring.flyway.schemas", () -> SCHEMA);
        registry.add("spring.flyway.default-schema", () -> SCHEMA);
    }

    @Autowired JdbcTemplate jdbc;
    @Autowired ReservationReleaseApplicationService releases;
    @Autowired PlatformTransactionManager transactions;
    @Autowired Environment environment;
    @Autowired ObjectMapper json;

    @Test
    @Order(1)
    void small() throws Exception {
        compare("small", 40, BAD, false);
        compare("small-control", 40, 0, false);
    }

    @Test
    @Order(2)
    void backlog() throws Exception {
        compare("backlog", 6653, BAD, false);
        compare("control", 6653, 0, false);
    }

    @Test
    @Order(3)
    void realPolls() throws Exception {
        compare("real", 40, BAD, true);
    }

    private void compare(String name, int healthy, int bad, boolean real) throws Exception {
        Instant anchor = real ? Instant.now().truncatedTo(java.time.temporal.ChronoUnit.SECONDS) : EPOCH;
        String seed = sql("seed").replace("@healthy@", Integer.toString(healthy))
                .replace("@bad@", Integer.toString(bad)).replace("@anchor@", anchor.toString());
        assertThat(jdbc.queryForObject("SELECT current_schema()", String.class)).isEqualTo(SCHEMA);
        for (boolean fixed : List.of(false, true)) {
            new TransactionTemplate(transactions).executeWithoutResult(status -> jdbc.execute(seed));
            var trial = new Trial(fixed, real, anchor);
            trial.checkState(healthy, bad, 0);
            if (real) {
                trial.schedule();
            } else {
                while (trial.current.healthyOrders() > 0) {
                    trial.tick();
                    if (!fixed && bad > 0 && trial.batches.size() == 3) {
                        break;
                    }
                    assertThat(trial.batches.size()).isLessThan(healthy + 5);
                    trial.clock.now = trial.clock.now.plusSeconds(30);
                }
            }
            trial.finish(name, healthy, bad);
        }
    }

    private String sql(String name) throws IOException {
        return new ClassPathResource("backlog/" + name + ".sql").getContentAsString(StandardCharsets.UTF_8);
    }

    private record QueueState(int healthyOrders, int healthyReservations, int badOrders, int badReservations,
                              Instant oldest) {
        Long age(Instant instant) {
            return oldest == null ? null : Duration.between(oldest, instant).toSeconds();
        }
    }

    private QueueState state() {
        return jdbc.queryForObject("""
                SELECT count(DISTINCT order_id) FILTER (WHERE order_number LIKE 'OK-%'),
                       count(*) FILTER (WHERE order_number LIKE 'OK-%'),
                       count(DISTINCT order_id) FILTER (WHERE order_number LIKE 'BAD-%'),
                       count(*) FILTER (WHERE order_number LIKE 'BAD-%'),
                       min(expires_at) FILTER (WHERE order_number LIKE 'OK-%')
                  FROM inventory_reservations r JOIN sales_orders o ON o.id = r.order_id
                 WHERE r.status IN ('ACTIVE','PARTIALLY_SHIPPED')
                """, (rs, n) -> {
            Timestamp oldest = rs.getTimestamp(5);
            return new QueueState(rs.getInt(1), rs.getInt(2), rs.getInt(3), rs.getInt(4),
                    oldest == null ? null : oldest.toInstant());
        });
    }

    private record Batch(int poll, String at, int releasedOrders, int releasedReservations,
                         int remainingOrders, int remainingReservations, Long oldestBeforeSeconds,
                         Long oldestAfterSeconds, List<String> creditFailures, boolean aborted, int quarantined) {
    }

    private final class Trial {
        final boolean fixed;
        final boolean real;
        final TestClock clock;
        final SimpleMeterRegistry registry = new SimpleMeterRegistry();
        final Map<UUID, String> badNames = new LinkedHashMap<>();
        final Map<String, Integer> attempts = new LinkedHashMap<>();
        final List<String> failed = new ArrayList<>();
        final List<Batch> batches = new ArrayList<>();
        final Runnable expire;
        final QueueState initial = state();
        QueueState current = initial;

        Trial(boolean fixed, boolean real, Instant anchor) {
            this.fixed = fixed;
            this.real = real;
            this.clock = new TestClock(anchor);
            jdbc.query("SELECT id, order_number FROM sales_orders WHERE order_number LIKE 'BAD-%'",
                    rs -> { badNames.put(rs.getObject(1, UUID.class), rs.getString(2)); });
            // Observe the real application's exception after rollback, before either scheduler sees it.
            var proxy = new ProxyFactory(releases);
            proxy.setProxyTargetClass(true);
            proxy.addAdvice((MethodInterceptor) call -> {
                try {
                    return call.proceed();
                } catch (BusinessException ex) {
                    assertThat(ex.errorCode()).isEqualTo("CREDIT_RELEASE_CONFLICT");
                    assertThat(ex.getMessage()).isEqualTo("Cannot release more credit than is reserved");
                    String number = badNames.get(call.getArguments()[0]);
                    assertThat(number).isNotNull();
                    failed.add(number);
                    attempts.merge(number, 1, Integer::sum);
                    throw ex;
                }
            });
            var observed = (ReservationReleaseApplicationService) proxy.getProxy();
            if (fixed) {
                var scheduler = new ReservationExpiryScheduler(jdbc, observed, registry,
                        real ? Clock.systemUTC() : clock);
                expire = scheduler::expireBatch;
            } else {
                expire = new LegacyExpiryScheduler(jdbc, observed, registry)::expireBatch;
            }
        }

        void tick() {
            Instant now = real ? Instant.now() : clock.instant();
            failed.clear();
            boolean aborted = false;
            try {
                expire.run();
            } catch (BusinessException ex) {
                assertThat(fixed).isFalse();
                assertThat(ex.errorCode()).isEqualTo("CREDIT_RELEASE_CONFLICT");
                aborted = true;
            }
            QueueState next = state();
            int released = current.healthyOrders() - next.healthyOrders();
            int reservations = current.healthyReservations() - next.healthyReservations();
            assertThat(reservations).isEqualTo(2 * released);
            assertThat(released + failed.size()).isBetween(1, 25);
            assertThat(next.badReservations()).isEqualTo(initial.badReservations());
            assertThat(registry.get("reservation_expired_total").counter().count())
                    .isEqualTo(initial.healthyOrders() - next.healthyOrders());
            int quarantined = fixed
                    ? (int) registry.get("reservation_expiry_quarantined_orders").gauge().value() : 0;
            batches.add(new Batch(batches.size() + 1, now.toString(), released, reservations,
                    next.healthyOrders(), next.healthyReservations(), current.age(now), next.age(now),
                    List.copyOf(failed), aborted, quarantined));
            current = next;
        }

        void schedule() throws Exception {
            Class<?> type = fixed ? ReservationExpiryScheduler.class : LegacyExpiryScheduler.class;
            String delay = type.getMethod("expireBatch").getAnnotation(Scheduled.class).fixedDelayString();
            Duration period = DurationStyle.detectAndParse(environment.resolveRequiredPlaceholders(delay));
            assertThat(period).isEqualTo(Duration.ofSeconds(30));
            var done = new CompletableFuture<Void>();
            var scheduler = new ThreadPoolTaskScheduler();
            scheduler.initialize();
            try {
                scheduler.scheduleWithFixedDelay(() -> {
                    try {
                        tick();
                        if (batches.size() == 3) {
                            done.complete(null);
                        }
                    } catch (Throwable error) {
                        done.completeExceptionally(error);
                    }
                }, period);
                done.get(120, TimeUnit.SECONDS);
            } finally {
                scheduler.shutdown();
            }
        }

        Map<String, Object> checkState(int healthy, int bad, int expired) throws IOException {
            assertThat(current.healthyOrders()).isEqualTo(healthy - expired);
            assertThat(current.healthyReservations()).isEqualTo((healthy - expired) * 2);
            assertThat(current.badOrders()).isEqualTo(bad);
            assertThat(current.badReservations()).isEqualTo(2 * bad);
            Map<String, Object> counts = jdbc.queryForMap(sql("reconcile"));
            counts.forEach((key, value) -> {
                int expected = switch (key) {
                    case "missing_order_credit" -> 2 * bad;
                    case "inventory_releases" -> 2 * expired;
                    case "credit_releases", "expiry_events", "expiry_audits" -> expired;
                    default -> 0;
                };
                assertThat(new java.math.BigDecimal(value.toString())).as(key).isEqualByComparingTo(String.valueOf(expected));
            });
            return counts;
        }

        void finish(String name, int healthy, int bad) throws IOException {
            boolean blocked = !fixed && bad > 0;
            int failures = attempts.values().stream().mapToInt(Integer::intValue).sum();
            if (blocked) {
                assertThat(batches).hasSize(3).allMatch(b -> b.aborted() && b.releasedOrders() == 0);
                assertThat(attempts).containsOnlyKeys("BAD-14").containsEntry("BAD-14", 3);
            } else if (bad > 0) {
                assertThat(batches.get(0).releasedOrders()).isEqualTo(11);
                assertThat(batches.get(1).releasedOrders()).isEqualTo(25);
                assertThat(batches.get(1).creditFailures()).isEmpty();
                assertThat(batches.get(2).creditFailures()).hasSize(bad);
                assertThat(attempts).hasSize(bad);
            } else {
                assertThat(attempts).isEmpty();
                assertThat(batches).hasSize((healthy + 24) / 25);
            }
            if (fixed) {
                assertThat(registry.get("reservation_expiry_failed_total").counter().count()).isEqualTo(failures);
                assertThat(batches.getLast().quarantined()).isEqualTo(bad);
            }
            var result = new LinkedHashMap<String, Object>();
            result.put("case", name);
            result.put("scheduler", fixed ? "after" : "before");
            result.put("postgres", jdbc.queryForObject("SHOW server_version", String.class));
            result.put("clock", real ? "real fixed delay" : "controlled");
            result.put("pollSeconds", 30);
            result.put("fixture", initial);
            result.put("pollsToDrain", blocked ? null : batches.size());
            result.put("peakOldestSeconds", batches.stream().mapToLong(Batch::oldestBeforeSeconds).max().orElseThrow());
            result.put("creditFailuresByOrder", attempts);
            result.put("creditFailures", failures);
            result.put("retriesExcludingFirstAttempts", failures - attempts.size());
            result.put("reconciliation", checkState(healthy, bad, blocked ? 0 : healthy));
            result.put("batches", batches);
            String file = name + (fixed ? "-after" : "-before") + ".json";
            Path output = Path.of(System.getenv("MF_BACKLOG_OUTPUT"), file);
            Files.writeString(output, json.writerWithDefaultPrettyPrinter().writeValueAsString(result) + "\n",
                    StandardOpenOption.CREATE_NEW);
            registry.close();
        }
    }

    private static final class TestClock extends Clock {
        private Instant now;
        TestClock(Instant now) { this.now = now; }
        @Override public ZoneId getZone() { return ZoneOffset.UTC; }
        @Override public Clock withZone(ZoneId zone) { return Clock.fixed(now, zone); }
        @Override public Instant instant() { return now; }
    }
}

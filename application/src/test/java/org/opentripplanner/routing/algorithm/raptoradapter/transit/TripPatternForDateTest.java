package org.opentripplanner.routing.algorithm.raptoradapter.transit;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotSame;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;

import java.time.LocalDate;
import java.util.List;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import org.opentripplanner.core.model.id.FeedScopedIdForTestFactory;
import org.opentripplanner.model.Frequency;
import org.opentripplanner.model.StopTime;
import org.opentripplanner.transit.model._data.TransitRepositoryForTest;
import org.opentripplanner.transit.model.framework.Deduplicator;
import org.opentripplanner.transit.model.network.Route;
import org.opentripplanner.transit.model.network.RoutingTripPattern;
import org.opentripplanner.transit.model.network.StopPattern;
import org.opentripplanner.transit.model.network.TripPattern;
import org.opentripplanner.transit.model.site.RegularStop;
import org.opentripplanner.transit.model.timetable.FrequencyEntry;
import org.opentripplanner.transit.model.timetable.ScheduledTripTimes;
import org.opentripplanner.transit.model.timetable.TripTimes;
import org.opentripplanner.transit.model.timetable.TripTimesFactory;

class TripPatternForDateTest {

  private static final TransitRepositoryForTest TEST_MODEL = TransitRepositoryForTest.of();
  private static final RegularStop STOP = TEST_MODEL.stop("TEST:STOP", 0, 0).build();
  private static final Route ROUTE = TransitRepositoryForTest.route("1").build();
  private static final ScheduledTripTimes TRIP_TIMES = TripTimesFactory.tripTimes(
    TransitRepositoryForTest.trip("1").withRoute(ROUTE).build(),
    List.of(new StopTime()),
    new Deduplicator()
  );
  private static final ScheduledTripTimes SECOND_TRIP_TIMES = TripTimesFactory.tripTimes(
    TransitRepositoryForTest.trip("2").withRoute(ROUTE).build(),
    List.of(new StopTime()),
    new Deduplicator()
  );
  private static final ScheduledTripTimes THIRD_TRIP_TIMES = TripTimesFactory.tripTimes(
    TransitRepositoryForTest.trip("3").withRoute(ROUTE).build(),
    List.of(new StopTime()),
    new Deduplicator()
  );
  private static final ScheduledTripTimes FREQUENCY_ONE_TIMES = TripTimesFactory.tripTimes(
    TransitRepositoryForTest.trip("frequency-1").withRoute(ROUTE).build(),
    List.of(new StopTime()),
    new Deduplicator()
  );
  private static final ScheduledTripTimes FREQUENCY_TWO_TIMES = TripTimesFactory.tripTimes(
    TransitRepositoryForTest.trip("frequency-2").withRoute(ROUTE).build(),
    List.of(new StopTime()),
    new Deduplicator()
  );

  static Stream<Arguments> testCases() {
    return Stream.of(
      List.of(
        new FrequencyEntry(new Frequency(TRIP_TIMES.getTrip(), 0, 86400, 600, false), TRIP_TIMES)
      ),
      List.of()
    ).map(Arguments::of);
  }

  @ParameterizedTest(name = "trip with frequencies {0} should be correctly filtered")
  @MethodSource("testCases")
  void shouldExcludeAndIncludeBasedOnFrequency(List<FrequencyEntry> freqs) {
    var stopTime = new StopTime();
    stopTime.setStop(STOP);
    StopPattern stopPattern = new StopPattern(List.of(stopTime));
    RoutingTripPattern tripPattern = TripPattern.of(FeedScopedIdForTestFactory.id("P1"))
      .withRoute(ROUTE)
      .withStopPattern(stopPattern)
      .build()
      .getRoutingTripPattern();

    var withFrequencies = new TripPatternForDate(
      tripPattern,
      List.of(TRIP_TIMES),
      freqs,
      LocalDate.now()
    );

    assertNull(withFrequencies.newWithFilteredTripTimes(t -> false));
    assertSame(withFrequencies, withFrequencies.newWithFilteredTripTimes(t -> true));
    assertNull(withFrequencies.newWithFilteredTripTimes(t -> t != TRIP_TIMES));
  }

  @Test
  void shouldKeepTheAcceptedScheduledTripWhenOnlyPartOfThePatternIsFiltered() {
    var stopTime = new StopTime();
    stopTime.setStop(STOP);
    StopPattern stopPattern = new StopPattern(List.of(stopTime));
    RoutingTripPattern tripPattern = TripPattern.of(FeedScopedIdForTestFactory.id("P2"))
      .withRoute(ROUTE)
      .withStopPattern(stopPattern)
      .build()
      .getRoutingTripPattern();
    var original = new TripPatternForDate(
      tripPattern,
      List.of(TRIP_TIMES, SECOND_TRIP_TIMES),
      List.of(),
      LocalDate.now()
    );

    var filtered = original.newWithFilteredTripTimes(t -> t == SECOND_TRIP_TIMES);

    assertNotSame(original, filtered);
    assertEquals(List.of(SECOND_TRIP_TIMES), filtered.tripTimes());
    assertEquals(List.of(), filtered.getFrequencies());
  }

  static Stream<Arguments> scheduledTripIndexes() {
    return Stream.of(Arguments.of(0), Arguments.of(1), Arguments.of(2));
  }

  @ParameterizedTest(name = "scheduled trip at index {0} can be filtered")
  @MethodSource("scheduledTripIndexes")
  void shouldFilterFirstMiddleAndLastScheduledTrip(int excludedIndex) {
    var stopTime = new StopTime();
    stopTime.setStop(STOP);
    var tripPattern = TripPattern.of(FeedScopedIdForTestFactory.id("P3"))
      .withRoute(ROUTE)
      .withStopPattern(new StopPattern(List.of(stopTime)))
      .build()
      .getRoutingTripPattern();
    var trips = List.of(TRIP_TIMES, SECOND_TRIP_TIMES, THIRD_TRIP_TIMES);
    var original = new TripPatternForDate(
      tripPattern,
      List.<TripTimes>of(TRIP_TIMES, SECOND_TRIP_TIMES, THIRD_TRIP_TIMES),
      List.of(),
      LocalDate.now()
    );

    var filtered = original.newWithFilteredTripTimes(t -> t != trips.get(excludedIndex));

    assertEquals(2, filtered.tripTimes().size());
    assertEquals(
      trips
        .stream()
        .filter(t -> t != trips.get(excludedIndex))
        .toList(),
      filtered.tripTimes()
    );
  }

  @Test
  void shouldFilterMixedScheduledAndFrequencyEntriesInOrderAndEvaluateEachOnce() {
    var stopTime = new StopTime();
    stopTime.setStop(STOP);
    var tripPattern = TripPattern.of(FeedScopedIdForTestFactory.id("P4"))
      .withRoute(ROUTE)
      .withStopPattern(new StopPattern(List.of(stopTime)))
      .build()
      .getRoutingTripPattern();
    var frequencyOne = new FrequencyEntry(
      new Frequency(FREQUENCY_ONE_TIMES.getTrip(), 0, 86400, 600, false),
      FREQUENCY_ONE_TIMES
    );
    var frequencyTwo = new FrequencyEntry(
      new Frequency(FREQUENCY_TWO_TIMES.getTrip(), 0, 86400, 600, false),
      FREQUENCY_TWO_TIMES
    );
    var original = new TripPatternForDate(
      tripPattern,
      List.<TripTimes>of(TRIP_TIMES, SECOND_TRIP_TIMES, THIRD_TRIP_TIMES),
      List.of(frequencyOne, frequencyTwo),
      LocalDate.now()
    );
    var calls = new int[1];

    var filtered = original.newWithFilteredTripTimes(t -> {
      calls[0]++;
      return t != SECOND_TRIP_TIMES && t != FREQUENCY_ONE_TIMES;
    });

    assertEquals(5, calls[0]);
    assertEquals(List.of(TRIP_TIMES, THIRD_TRIP_TIMES), filtered.tripTimes());
    assertEquals(List.of(frequencyTwo), filtered.getFrequencies());
  }
}

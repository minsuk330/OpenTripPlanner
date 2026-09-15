package org.opentripplanner.routing.algorithm.raptoradapter.transit.request;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.time.LocalDate;
import java.util.BitSet;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.opentripplanner.core.model.id.FeedScopedIdForTestFactory;
import org.opentripplanner.model.Frequency;
import org.opentripplanner.model.StopTime;
import org.opentripplanner.raptor.spi.SearchDirection;
import org.opentripplanner.routing.algorithm.raptoradapter.transit.TripPatternForDate;
import org.opentripplanner.transit.model._data.TransitRepositoryForTest;
import org.opentripplanner.transit.model.framework.Deduplicator;
import org.opentripplanner.transit.model.network.Route;
import org.opentripplanner.transit.model.network.RoutingTripPattern;
import org.opentripplanner.transit.model.network.StopPattern;
import org.opentripplanner.transit.model.network.TripPattern;
import org.opentripplanner.transit.model.site.RegularStop;
import org.opentripplanner.transit.model.timetable.FrequencyEntry;
import org.opentripplanner.transit.model.timetable.ScheduledTripTimes;
import org.opentripplanner.transit.model.timetable.Trip;
import org.opentripplanner.transit.model.timetable.TripTimesFactory;

class TripPatternForDatesTest {

  private static final int FREQUENCY_START = 7 * 60 * 60;
  private static final int FREQUENCY_END = 23 * 60 * 60;
  private static final int HEADWAY = 300;
  private static final Route ROUTE = TransitRepositoryForTest.route("1").build();
  private static final LocalDate SERVICE_DATE = LocalDate.of(2024, 11, 1);

  @Test
  void forwardSearchInRange() {
    var result = getTestSubjectWithExactFrequency()
      .createCustomizedTripSearch(SearchDirection.FORWARD)
      .search(FREQUENCY_END - HEADWAY, 0);
    assertTrue(result.time() >= FREQUENCY_END - HEADWAY);
    assertTrue(result.time() < FREQUENCY_END);
  }

  @Test
  void forwardSearchOutOfRange() {
    var result = getTestSubjectWithExactFrequency()
      .createCustomizedTripSearch(SearchDirection.FORWARD)
      .search(FREQUENCY_END, 0);
    assertTrue(result.empty());
  }

  @Test
  void reverseSearchInRange() {
    var result = getTestSubjectWithExactFrequency()
      .createCustomizedTripSearch(SearchDirection.REVERSE)
      .search(FREQUENCY_START, 0);
    assertEquals(FREQUENCY_START, result.time());
  }

  @Test
  void reverseSearchOutOfRange() {
    var result = getTestSubjectWithExactFrequency()
      .createCustomizedTripSearch(SearchDirection.REVERSE)
      .search(FREQUENCY_START - 1, 0);
    assertTrue(result.empty());
  }

  @Test
  void departureTimeDeltaIsExact() {
    var subject = getTestSubjectWithExactFrequency();

    assertEquals(0, subject.arrivalTime(0, 0));
    assertEquals(0, subject.departureTime(0, 0));
    assertEquals(300, subject.arrivalTime(1, 0));
    assertEquals(300, subject.departureTime(1, 0));
  }

  @Test
  void largeDepartureDeltaUsesExactFallback() {
    var subject = getTestSubjectWithExactFrequency(40_000);

    assertEquals(0, subject.departureTime(0, 0));
    assertEquals(300, subject.arrivalTime(1, 0));
    assertEquals(40_000, subject.departureTime(1, 0));
  }

  @Test
  void fallbackKeepsValuesWrittenAtLaterStopsOfEarlierTrips() {
    var testModel = TransitRepositoryForTest.of();
    var stop1 = testModel.stop("FEED:FALLBACK_STOP1", 0, 0).build();
    var stop2 = testModel.stop("FEED:FALLBACK_STOP2", 0, 0).build();
    var stopPattern = new StopPattern(
      List.of(stopTime(stop1, 0, 0, 0), stopTime(stop2, 300, 300, 1))
    );
    var tripPattern = TripPattern.of(FeedScopedIdForTestFactory.id("FALLBACK_PATTERN"))
      .withRoute(ROUTE)
      .withStopPattern(stopPattern)
      .build()
      .getRoutingTripPattern();
    var deduplicator = new Deduplicator();
    var firstTrip = TransitRepositoryForTest.trip("fallback-1").withRoute(ROUTE).build();
    var secondTrip = TransitRepositoryForTest.trip("fallback-2").withRoute(ROUTE).build();
    var firstTripTimes = TripTimesFactory.tripTimes(
      firstTrip,
      List.of(stopTime(stop1, 0, 0, 0), stopTime(stop2, 300, 300, 1)),
      deduplicator
    );
    var secondTripTimes = TripTimesFactory.tripTimes(
      secondTrip,
      List.of(stopTime(stop1, 600, 40_000, 0), stopTime(stop2, 900, 900, 1)),
      deduplicator
    );
    var boardingAndAlightingPossible = new BitSet(2);
    boardingAndAlightingPossible.set(0, 2);

    var subject = new TripPatternForDates(
      tripPattern,
      new TripPatternForDate[] {
        new TripPatternForDate(
          tripPattern,
          List.of(firstTripTimes, secondTripTimes),
          List.of(),
          SERVICE_DATE
        ),
      },
      new int[] { 0 },
      boardingAndAlightingPossible,
      boardingAndAlightingPossible,
      0
    );

    // The second trip's first stop forces promotion at index 1. Index 2 was
    // already written for the first trip and must survive the promotion.
    assertEquals(0, subject.departureTime(0, 0));
    assertEquals(40_000, subject.departureTime(0, 1));
    assertEquals(300, subject.departureTime(1, 0));
    assertEquals(900, subject.departureTime(1, 1));
  }

  private static TripPatternForDates getTestSubjectWithExactFrequency() {
    return getTestSubjectWithExactFrequency(300);
  }

  private static TripPatternForDates getTestSubjectWithExactFrequency(int stop2DepartureTime) {
    var testModel = TransitRepositoryForTest.of();
    var stop1 = testModel.stop("FEED:STOP1", 0, 0).build();
    var stop2 = testModel.stop("FEED:STOP2", 0, 0).build();

    var stopTime1 = new StopTime();
    stopTime1.setStop(stop1);
    stopTime1.setArrivalTime(0);
    stopTime1.setDepartureTime(0);
    stopTime1.setStopSequence(0);
    var stopTime2 = new StopTime();
    stopTime2.setStop(stop2);
    stopTime2.setArrivalTime(300);
    stopTime2.setDepartureTime(stop2DepartureTime);
    stopTime2.setStopSequence(1);
    StopPattern stopPattern = new StopPattern(List.of(stopTime1, stopTime2));
    RoutingTripPattern tripPattern = TripPattern.of(FeedScopedIdForTestFactory.id("P1"))
      .withRoute(ROUTE)
      .withStopPattern(stopPattern)
      .build()
      .getRoutingTripPattern();

    Trip trip = TransitRepositoryForTest.trip("1").withRoute(ROUTE).build();
    final ScheduledTripTimes tripTimes = TripTimesFactory.tripTimes(
      trip,
      List.of(stopTime1, stopTime2),
      new Deduplicator()
    );

    var frequency = new Frequency(trip, FREQUENCY_START, FREQUENCY_END, HEADWAY, true);

    var boardingAndAlightingPossible = new BitSet(2);
    boardingAndAlightingPossible.set(0);
    boardingAndAlightingPossible.set(1);

    return new TripPatternForDates(
      tripPattern,
      new TripPatternForDate[] {
        new TripPatternForDate(
          tripPattern,
          List.of(tripTimes),
          List.of(new FrequencyEntry(frequency, tripTimes)),
          SERVICE_DATE
        ),
      },
      new int[] { 0 },
      boardingAndAlightingPossible,
      boardingAndAlightingPossible,
      0
    );
  }

  private static StopTime stopTime(
    RegularStop stop,
    int arrivalTime,
    int departureTime,
    int sequence
  ) {
    var stopTime = new StopTime();
    stopTime.setStop(stop);
    stopTime.setArrivalTime(arrivalTime);
    stopTime.setDepartureTime(departureTime);
    stopTime.setStopSequence(sequence);
    return stopTime;
  }
}

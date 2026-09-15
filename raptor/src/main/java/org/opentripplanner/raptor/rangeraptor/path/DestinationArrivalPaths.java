package org.opentripplanner.raptor.rangeraptor.path;

import java.util.ArrayList;
import java.util.Collection;
import java.util.List;
import java.util.Optional;
import java.util.stream.Stream;
import javax.annotation.Nullable;
import org.opentripplanner.raptor.api.model.RaptorAccessEgress;
import org.opentripplanner.raptor.api.path.AccessPathLeg;
import org.opentripplanner.raptor.api.path.EgressPathLeg;
import org.opentripplanner.raptor.api.path.PathLeg;
import org.opentripplanner.raptor.api.path.RaptorPath;
import org.opentripplanner.raptor.api.path.TransitPathLeg;
import org.opentripplanner.raptor.api.view.ArrivalView;
import org.opentripplanner.raptor.path.Path;
import org.opentripplanner.raptor.rangeraptor.debug.DebugHandlerFactory;
import org.opentripplanner.raptor.rangeraptor.internalapi.DebugHandler;
import org.opentripplanner.raptor.rangeraptor.internalapi.SlackProvider;
import org.opentripplanner.raptor.rangeraptor.internalapi.WorkerLifeCycle;
import org.opentripplanner.raptor.rangeraptor.transit.RaptorTransitCalculator;
import org.opentripplanner.raptor.spi.RaptorConstants;
import org.opentripplanner.raptor.spi.RaptorCostCalculator;
import org.opentripplanner.raptor.spi.RaptorStopNameResolver;
import org.opentripplanner.raptor.spi.RaptorTripSchedule;
import org.opentripplanner.raptor.util.paretoset.ParetoComparator;
import org.opentripplanner.raptor.util.paretoset.ParetoSet;
import org.opentripplanner.utils.lang.OtpNumberFormat;
import org.opentripplanner.utils.logging.Throttle;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * The responsibility of this class is to collect result paths for destination arrivals. It does so
 * using a pareto set. The comparator is passed in as an argument to the constructor. This make is
 * possible to collect different sets in different scenarios.
 * <p/>
 * Depending on the pareto comparator passed into the constructor this class grantee that the best
 * paths with respect to <em>arrival time</em>, <em>rounds</em> and <em>travel duration</em> are
 * found. You may also add <em>cost</em> as a criteria (multi-criteria search).
 * <p/>
 * This class is a thin wrapper around a ParetoSet of {@link RaptorPath}s. Before paths are added
 * the arrival time is checked against the arrival time limit.
 *
 * @param <T> The TripSchedule type defined by the user of the raptor API.
 */
public class DestinationArrivalPaths<T extends RaptorTripSchedule> {

  private static final Logger LOG = LoggerFactory.getLogger(DestinationArrivalPaths.class);
  private static final Throttle THROTTLE_MISS_MATCH = Throttle.ofOneSecond();

  private final ParetoSet<RaptorPath<T>> paths;
  private final RaptorTransitCalculator<T> transitCalculator;

  @Nullable
  private final RaptorCostCalculator<T> costCalculator;

  private final SlackProvider slackProvider;
  private final PathMapper<T> pathMapper;
  private final DebugHandler<RaptorPath<?>> debugPathHandler;
  private final RaptorStopNameResolver stopNameResolver;

  /**
   * Request-local candidate used by {@link #qualify(int, int, int, int, int)}. The Pareto set
   * only reads this value while qualifying it and never stores it, so reusing one instance avoids
   * allocating a full {@link Path} for every heuristic candidate. Debug mode keeps the old
   * immutable path because its listener may retain the rejected value.
   */
  @Nullable
  private final MutableDummyPath<T> reusableDummyPath;

  private boolean reachedCurrentRound = false;
  private int iterationDepartureTime = -1;

  public DestinationArrivalPaths(
    ParetoComparator<RaptorPath<T>> paretoComparator,
    RaptorTransitCalculator<T> transitCalculator,
    @Nullable RaptorCostCalculator<T> costCalculator,
    SlackProvider slackProvider,
    PathMapper<T> pathMapper,
    DebugHandlerFactory<T> debugHandlerFactory,
    RaptorStopNameResolver stopNameResolver,
    WorkerLifeCycle lifeCycle
  ) {
    this(
      paretoComparator,
      transitCalculator,
      costCalculator,
      slackProvider,
      pathMapper,
      debugHandlerFactory,
      stopNameResolver,
      lifeCycle,
      false
    );
  }

  /**
   * Create a destination path collector.
   *
   * @param scalarOnlyComparator {@code true} only when the comparator reads the scalar RaptorPath
   *     criteria. The reusable qualification candidate does not contain path legs. Callers using
   *     an arbitrary comparator must leave this {@code false} and use the immutable dummy path.
   */
  public DestinationArrivalPaths(
    ParetoComparator<RaptorPath<T>> paretoComparator,
    RaptorTransitCalculator<T> transitCalculator,
    @Nullable RaptorCostCalculator<T> costCalculator,
    SlackProvider slackProvider,
    PathMapper<T> pathMapper,
    DebugHandlerFactory<T> debugHandlerFactory,
    RaptorStopNameResolver stopNameResolver,
    WorkerLifeCycle lifeCycle,
    boolean scalarOnlyComparator
  ) {
    this.paths = ParetoSet.of(paretoComparator, debugHandlerFactory.paretoSetDebugPathListener());
    this.transitCalculator = transitCalculator;
    this.costCalculator = costCalculator;
    this.slackProvider = slackProvider;
    this.pathMapper = pathMapper;
    this.debugPathHandler = debugHandlerFactory.debugPathArrival();
    this.stopNameResolver = stopNameResolver;
    this.reusableDummyPath =
      scalarOnlyComparator && debugPathHandler == null ? new MutableDummyPath<>() : null;
    lifeCycle.onPrepareForNextRound(round -> clearReachedCurrentRoundFlag());
    lifeCycle.onSetupIteration(this::setRangeRaptorIterationDepartureTime);
  }

  public void add(ArrivalView<T> stopArrival, RaptorAccessEgress egressPath) {
    var destArrival = createDestinationArrivalView(stopArrival, egressPath);

    if (destArrival == null) {
      return;
    }

    var errors = new ArrayList<String>();

    rejectArrivalIfItExceedsTimeLimit(destArrival).ifPresent(errors::add);

    if (errors.isEmpty()) {
      addDestinationArrivalToPaths(destArrival);
    } else {
      debugReject(destArrival, String.join(" ", errors));
    }
  }

  private void addDestinationArrivalToPaths(DestinationArrival<T> destArrival) {
    RaptorPath<T> path = pathMapper.mapToPath(destArrival);

    assertGeneralizedCostIsCalculatedCorrectByMapper(destArrival, path);

    boolean added = paths.add(path);
    if (added) {
      reachedCurrentRound = true;
    }
  }

  /**
   * Check if destination was reached in the current round.
   */
  public boolean isReachedCurrentRound() {
    return reachedCurrentRound;
  }

  public void setRangeRaptorIterationDepartureTime(int iterationDepartureTime) {
    this.iterationDepartureTime = iterationDepartureTime;
  }

  public boolean isEmpty() {
    return paths.isEmpty();
  }

  public boolean qualify(
    int departureTime,
    int arrivalTime,
    int numberOfTransfers,
    int cost,
    int c2
  ) {
    if (reusableDummyPath != null) {
      reusableDummyPath.set(
        iterationDepartureTime,
        departureTime,
        arrivalTime,
        numberOfTransfers,
        cost,
        c2
      );
      return paths.qualify(reusableDummyPath);
    }
    return paths.qualify(
      Path.dummyPath(
        iterationDepartureTime,
        departureTime,
        arrivalTime,
        numberOfTransfers,
        cost,
        c2
      )
    );
  }

  /**
   * A request-local, allocation-free representation of a path used only while a Pareto candidate
   * is compared. It deliberately exposes no legs; the built-in path comparators only inspect the
   * scalar criteria below. Debug mode uses the regular immutable {@link Path} instead.
   */
  private static final class MutableDummyPath<S extends RaptorTripSchedule> implements
    RaptorPath<S> {

    private int iterationDepartureTime;
    private int startTime;
    private int endTime;
    private int numberOfTransfers;
    private int c1;
    private int c2;

    void set(
      int iterationDepartureTime,
      int startTime,
      int endTime,
      int numberOfTransfers,
      int c1,
      int c2
    ) {
      this.iterationDepartureTime = iterationDepartureTime;
      this.startTime = startTime;
      this.endTime = endTime;
      this.numberOfTransfers = numberOfTransfers;
      this.c1 = c1;
      this.c2 = c2;
    }

    @Override
    public int rangeRaptorIterationDepartureTime() {
      return iterationDepartureTime;
    }

    @Override
    public int startTime() {
      return startTime;
    }

    @Override
    public int startTimeInclusivePenalty() {
      return startTime;
    }

    @Override
    public int endTime() {
      return endTime;
    }

    @Override
    public int endTimeInclusivePenalty() {
      return endTime;
    }

    @Override
    public int numberOfTransfers() {
      return numberOfTransfers;
    }

    @Override
    public int numberOfTransfersExAccessEgress() {
      return 0;
    }

    @Override
    public int c1() {
      return c1;
    }

    @Override
    public int c2() {
      return c2;
    }

    @Override
    public AccessPathLeg<S> accessLeg() {
      return null;
    }

    @Override
    public EgressPathLeg<S> egressLeg() {
      return null;
    }

    @Override
    public List<Integer> listStops() {
      return List.of();
    }

    @Override
    public int waitTime() {
      return 0;
    }

    @Override
    public Stream<PathLeg<S>> legStream() {
      return Stream.empty();
    }

    @Override
    public Stream<TransitPathLeg<S>> transitLegs() {
      return Stream.empty();
    }

    @Override
    public String toStringDetailed(RaptorStopNameResolver stopNameResolver) {
      return toString();
    }

    @Override
    public String toString(RaptorStopNameResolver stopNameResolver) {
      return "MutableDummyPath{" + startTime + "->" + endTime + "}";
    }
  }

  public Collection<RaptorPath<T>> listPaths() {
    return paths.stream().toList();
  }

  public void debugReject(ArrivalView<T> stopArrival, RaptorAccessEgress egress, String reason) {
    if (isDebugOn()) {
      var destinationArrival = createDestinationArrivalView(stopArrival, egress);
      if (destinationArrival != null) {
        debugReject(destinationArrival, reason);
      }
    }
  }

  public void debugReject(DestinationArrival<T> arrival, String reason) {
    if (isDebugOn()) {
      var path = pathMapper.mapToPath(arrival);
      debugPathHandler.reject(path, null, reason);
    }
  }

  @Override
  public String toString() {
    return paths.toString(p -> p.toString(stopNameResolver));
  }

  public final boolean isDebugOn() {
    return debugPathHandler != null;
  }

  /* private methods */

  private void clearReachedCurrentRoundFlag() {
    reachedCurrentRound = false;
  }

  @Nullable
  private DestinationArrival<T> createDestinationArrivalView(
    ArrivalView<T> stopArrival,
    RaptorAccessEgress egressPath
  ) {
    int departureTime = transitCalculator.calculateEgressDepartureTime(
      stopArrival.arrivalTime(),
      egressPath,
      slackProvider.transferSlack()
    );
    if (departureTime == RaptorConstants.TIME_NOT_SET) {
      return null;
    }

    int arrivalTime = transitCalculator.plusDuration(departureTime, egressPath.durationInSeconds());

    int waitTimeInSeconds = Math.abs(departureTime - stopArrival.arrivalTime());

    int additionalCost;

    // If the aggregatedCost exist(McRaptor), then the cost of waiting is added.
    if (costCalculator != null) {
      additionalCost = egressPath.c1();
      additionalCost += costCalculator.waitCost(waitTimeInSeconds);
      additionalCost += costCalculator.costEgress(egressPath.stop(), egressPath.hasRides());
    }
    // If the aggregatedCost is zero(StdRaptor), then cost calculation is skipped.
    else {
      additionalCost = RaptorConstants.ZERO;
    }

    return new DestinationArrival<>(
      egressPath,
      stopArrival,
      arrivalTime,
      additionalCost,
      stopArrival.c2()
    );
  }

  /**
   * If the total cost generated by the mapper is not equal to the total cost calculated by Raptor,
   * there is probably a mistake in the mapper! This is a rather critical error and should be fixed.
   * To avoid dropping legal paths from the result set, we log this as an error and allow the path
   * to be included in the result!!!
   * <p>
   * The path mapper might not map the cost to each leg exactly as the Raptor does but the total
   * should be the same. Raptor only have stop-arrival, while the path have legs. A transit leg
   * alight BEFORE the transit stop arrival due to alight-slack.
   */
  private void assertGeneralizedCostIsCalculatedCorrectByMapper(
    DestinationArrival<T> destArrival,
    RaptorPath<T> path
  ) {
    if (path.c1() != destArrival.c1()) {
      THROTTLE_MISS_MATCH.throttle(() ->
        LOG.warn(
          "Cost mismatch - Mapper: {}, stop-arrivals: {}, path: {}  {}",
          OtpNumberFormat.formatCostCenti(path.c1()),
          raptorCostsAsString(destArrival),
          path.toStringDetailed(stopNameResolver),
          THROTTLE_MISS_MATCH.setupInfo()
        )
      );
    }
  }

  /**
   * Return the cost of all stop arrivals including the destination in reverse order:
   * <p>
   * {@code $1200 $950 $600} (Egress, bus, and access arrival)
   */
  private String raptorCostsAsString(DestinationArrival<T> destArrival) {
    var arrivalCosts = new ArrayList<String>();
    ArrivalView<?> it = destArrival;
    while (it != null) {
      arrivalCosts.add(OtpNumberFormat.formatCostCenti(it.c1()));
      it = it.previous();
    }
    // Remove decimals if zero
    return String.join(" ", arrivalCosts).replaceAll("\\.00", "");
  }

  private Optional<String> rejectArrivalIfItExceedsTimeLimit(ArrivalView<T> destArrival) {
    var egress = destArrival.egressPath().egress();
    int arrivalTime = transitCalculator.timeMinusPenalty(destArrival.arrivalTime(), egress);
    if (transitCalculator.exceedsTimeLimit(arrivalTime)) {
      return Optional.of(transitCalculator.exceedsTimeLimitReason());
    }
    return Optional.empty();
  }
}

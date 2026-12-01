package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/types"
	waLog "go.mau.fi/whatsmeow/util/log"
)

// presenceCall records one SendPresence call and whether its context was already done.
type presenceCall struct {
	state      types.Presence
	ctxDoneErr error
}

type fakePresenceClient struct {
	connected bool
	loggedIn  bool
	failOn    map[types.Presence]error
	calls     []presenceCall
	sent      chan types.Presence // optional: signals each send to a test running pulse in a goroutine
}

func (f *fakePresenceClient) IsConnected() bool { return f.connected }
func (f *fakePresenceClient) IsLoggedIn() bool  { return f.loggedIn }
func (f *fakePresenceClient) SendPresence(ctx context.Context, state types.Presence) error {
	f.calls = append(f.calls, presenceCall{state: state, ctxDoneErr: ctx.Err()})
	if f.sent != nil {
		f.sent <- state
	}
	return f.failOn[state]
}

func (f *fakePresenceClient) states() []types.Presence {
	out := make([]types.Presence, len(f.calls))
	for i, c := range f.calls {
		out[i] = c.state
	}
	return out
}

// testActivity returns a pulse with a movable clock and a zero hold, so tests run instantly.
func testActivity(client *fakePresenceClient) (*deviceActivity, *time.Time) {
	clock := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	a := newDeviceActivity(client, waLog.Noop)
	a.onlineFor = 0
	a.now = func() time.Time { return clock }
	return a, &clock
}

func assertStates(t *testing.T, got []types.Presence, want ...types.Presence) {
	t.Helper()
	if len(got) != len(want) {
		t.Fatalf("presence calls = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("presence calls = %v, want %v", got, want)
		}
	}
}

func TestFirstCheckSendsAvailableThenUnavailable(t *testing.T) {
	client := &fakePresenceClient{connected: true, loggedIn: true}
	a, clock := testActivity(client)

	a.pulseIfDue(context.Background())

	assertStates(t, client.states(), types.PresenceAvailable, types.PresenceUnavailable)
	if !a.lastPulse.Equal(*clock) {
		t.Fatalf("lastPulse = %v, want %v", a.lastPulse, *clock)
	}
}

func TestNoSecondPulseUntilIntervalHasPassed(t *testing.T) {
	client := &fakePresenceClient{connected: true, loggedIn: true}
	a, clock := testActivity(client)
	a.pulseIfDue(context.Background())

	*clock = clock.Add(activityInterval - time.Minute)
	a.pulseIfDue(context.Background())
	if len(client.calls) != 2 {
		t.Fatalf("pulse repeated before the interval: %v", client.states())
	}

	*clock = clock.Add(time.Minute)
	a.pulseIfDue(context.Background())
	assertStates(t, client.states(), types.PresenceAvailable, types.PresenceUnavailable,
		types.PresenceAvailable, types.PresenceUnavailable)
}

func TestDisconnectedClientIsSkippedAndRetriedLater(t *testing.T) {
	client := &fakePresenceClient{connected: false, loggedIn: true}
	a, _ := testActivity(client)

	a.pulseIfDue(context.Background())
	if len(client.calls) != 0 || !a.due() {
		t.Fatalf("pulse sent while disconnected: %v (due=%v)", client.states(), a.due())
	}

	client.connected = true
	a.pulseIfDue(context.Background())
	assertStates(t, client.states(), types.PresenceAvailable, types.PresenceUnavailable)
}

func TestFailedAvailableSendsNothingElseAndStaysDue(t *testing.T) {
	client := &fakePresenceClient{connected: true, loggedIn: true,
		failOn: map[types.Presence]error{types.PresenceAvailable: errors.New("socket closed")}}
	a, _ := testActivity(client)

	a.pulseIfDue(context.Background())

	assertStates(t, client.states(), types.PresenceAvailable)
	if !a.due() {
		t.Fatal("a failed pulse must stay due so the next tick retries it")
	}
}

func TestFailedUnavailableStaysDue(t *testing.T) {
	client := &fakePresenceClient{connected: true, loggedIn: true,
		failOn: map[types.Presence]error{types.PresenceUnavailable: errors.New("timeout")}}
	a, _ := testActivity(client)

	a.pulseIfDue(context.Background())

	assertStates(t, client.states(), types.PresenceAvailable, types.PresenceUnavailable)
	if !a.due() {
		t.Fatal("a pulse whose 'unavailable' failed must be retried")
	}
}

func TestShutdownDuringHoldStillSendsUnavailable(t *testing.T) {
	// The channel hands each send to this goroutine, so client.calls is read only after
	// pulse has returned (no data race).
	client := &fakePresenceClient{connected: true, loggedIn: true, sent: make(chan types.Presence, 2)}
	a, _ := testActivity(client)
	a.onlineFor = time.Hour // the hold would block the test if cancellation were ignored

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- a.pulse(ctx) }()

	// Wait until "available" has gone out, then cancel during the hold.
	select {
	case <-client.sent:
	case <-time.After(5 * time.Second):
		t.Fatal("'available' was never sent")
	}
	cancel()

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("pulse returned %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("pulse did not return after cancellation")
	}
	assertStates(t, client.states(), types.PresenceAvailable, types.PresenceUnavailable)
	if client.calls[1].ctxDoneErr != nil {
		t.Fatalf("'unavailable' was sent with a done context: %v", client.calls[1].ctxDoneErr)
	}
}

func TestCancelledContextSendsNothing(t *testing.T) {
	client := &fakePresenceClient{connected: true, loggedIn: true}
	a, _ := testActivity(client)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	a.pulseIfDue(ctx)

	if len(client.calls) != 0 {
		t.Fatalf("pulse sent after shutdown began: %v", client.states())
	}
}

func TestNudgeNeverBlocks(t *testing.T) {
	a := newDeviceActivity(&fakePresenceClient{}, waLog.Noop)
	done := make(chan struct{})
	go func() {
		a.nudge()
		a.nudge() // buffer is full now; this one must be dropped, not block
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("nudge blocked")
	}
}

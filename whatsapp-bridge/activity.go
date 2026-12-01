package main

// Device-activity pulse: keeps WhatsApp from logging this linked device out as "unused".
//
// Why (2026-12-01): the phone's Linked Devices screen showed "PSCAP11 WhatsApp Bridge -
// Logging out today. Open WhatsApp on this device to stay logged in." The bridge had been
// connected and storing messages the whole time, so an open socket does not count as use.
// An official client counts as used when it is opened, and opening it sends presence
// "available"; whatsmeow's SendPresence(PresenceAvailable) also sends the "unified_session"
// node that official clients send at that moment. This bridge never sent presence, so after
// pairing (2026-10-22) WhatsApp saw no use. whatsmeow's own comment on SendPresence says:
// "You should call this at least once after connecting".
//
// What it does: one pulse when the bridge starts, then one whenever `interval` has passed
// since the last good pulse. A pulse sends "available", waits `onlineFor`, then sends
// "unavailable". Staying "available" would show the account as online to contacts and stop
// the phone from ringing for new messages, so the online window is only a few seconds.
//
// The cause is inferred from the warning text and the code, not from WhatsApp documentation:
// after a deploy, check that the phone shows "Last active" for this device again.

import (
	"context"
	"fmt"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
	waLog "go.mau.fi/whatsmeow/util/log"
)

const (
	activityInterval    = 24 * time.Hour   // WhatsApp should see the device used at least this often
	activityCheckEvery  = 15 * time.Minute // loop cadence; also the retry delay after a failed pulse
	activityOnlineFor   = 5 * time.Second  // how long the account shows "online" per pulse
	activitySendTimeout = 30 * time.Second // per presence send; a hung socket must not stall the loop
)

// presenceClient is the part of *whatsmeow.Client the pulse needs. The interface exists so
// the tests can use a fake client instead of a live WhatsApp session.
type presenceClient interface {
	IsConnected() bool
	IsLoggedIn() bool
	SendPresence(ctx context.Context, state types.Presence) error
}

// Compile-time check that the real client still has these methods after a whatsmeow update.
var _ presenceClient = (*whatsmeow.Client)(nil)

type deviceActivity struct {
	client      presenceClient
	logger      waLog.Logger
	interval    time.Duration
	checkEvery  time.Duration
	onlineFor   time.Duration
	sendTimeout time.Duration
	now         func() time.Time // replaced in tests to move the clock
	wake        chan struct{}    // buffered (1): a pending nudge is enough, extra nudges are dropped

	// lastPulse is read and written only by the goroutine that calls pulseIfDue (run, or a
	// test), so it needs no lock. Zero means "no good pulse yet in this process".
	lastPulse time.Time
}

func newDeviceActivity(client presenceClient, logger waLog.Logger) *deviceActivity {
	return &deviceActivity{
		client:      client,
		logger:      logger,
		interval:    activityInterval,
		checkEvery:  activityCheckEvery,
		onlineFor:   activityOnlineFor,
		sendTimeout: activitySendTimeout,
		now:         time.Now,
		wake:        make(chan struct{}, 1),
	}
}

// nudge asks the loop to check now. It is called on every events.Connected, so a pulse that
// was due while the socket was down goes out as soon as the socket is back. A pulse is sent
// only when one is due, so a burst of reconnects (503 stream errors) sends nothing extra.
// Non-blocking: it never stalls whatsmeow's event dispatch.
func (a *deviceActivity) nudge() {
	select {
	case a.wake <- struct{}{}:
	default:
	}
}

// run checks at once, then on every tick or nudge, until ctx is cancelled.
func (a *deviceActivity) run(ctx context.Context) {
	ticker := time.NewTicker(a.checkEvery)
	defer ticker.Stop()
	for {
		a.pulseIfDue(ctx)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		case <-a.wake:
		}
	}
}

// due reports whether a pulse is owed: none yet in this process, or the last good one is at
// least `interval` old.
func (a *deviceActivity) due() bool {
	return a.lastPulse.IsZero() || a.now().Sub(a.lastPulse) >= a.interval
}

// pulseIfDue sends a pulse when one is owed and the client can send. It records the time only
// after both presence sends succeed, so any failure is retried on the next tick or nudge.
func (a *deviceActivity) pulseIfDue(ctx context.Context) {
	if !a.due() || ctx.Err() != nil {
		return
	}
	if !a.client.IsConnected() || !a.client.IsLoggedIn() {
		a.logger.Warnf("Device activity: pulse due but the client is not connected and logged in; will retry")
		return
	}
	if err := a.pulse(ctx); err != nil {
		a.logger.Warnf("Device activity: pulse failed, will retry within %s: %v", a.checkEvery, err)
		return
	}
	a.lastPulse = a.now()
	a.logger.Infof("Device activity: pulse sent (online %s); next due %s",
		a.onlineFor, a.lastPulse.Add(a.interval).Format(time.RFC3339))
}

// pulse sends "available", holds it for onlineFor, then sends "unavailable". The hold ends
// early if ctx is cancelled (shutdown), and "unavailable" is sent with a fresh context in that
// case too, so the account is never left showing "online" by this code.
func (a *deviceActivity) pulse(ctx context.Context) error {
	if err := a.send(ctx, types.PresenceAvailable); err != nil {
		return fmt.Errorf("presence available: %w", err)
	}
	hold := time.NewTimer(a.onlineFor)
	select {
	case <-hold.C:
	case <-ctx.Done():
		hold.Stop()
	}
	if err := a.send(context.Background(), types.PresenceUnavailable); err != nil {
		// "available" did go out, so the account may show online until the server times
		// the presence out or the next pulse (one tick away) sends "unavailable" again.
		return fmt.Errorf("presence unavailable: %w", err)
	}
	return nil
}

func (a *deviceActivity) send(parent context.Context, state types.Presence) error {
	ctx, cancel := context.WithTimeout(parent, a.sendTimeout)
	defer cancel()
	return a.client.SendPresence(ctx, state)
}

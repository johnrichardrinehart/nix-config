//go:build js && wasm

package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall/js"
	"time"
	"unicode"

	codepkg "github.com/polius/fsend/internal/code"
	"github.com/polius/fsend/internal/conv"
	"github.com/polius/fsend/internal/fserrors"
	"github.com/polius/fsend/internal/qrcode"
	"github.com/polius/fsend/internal/quicconn"
	"github.com/polius/fsend/internal/relay"
	"github.com/polius/fsend/internal/retry"
	"github.com/polius/fsend/internal/server"
	"github.com/polius/fsend/internal/signaling"
	"github.com/polius/fsend/internal/transfer"
	"github.com/polius/fsend/internal/uxlog"
	"github.com/polius/fsend/internal/version"
	"github.com/polius/fsend/internal/wire"
)

const (
	wasmProgressInterval = 50 * time.Millisecond
	maxInlineTextBytes   = 256 * 1024
	pairTTL              = time.Hour
	joinRetryBudget      = 6 * time.Second
	relayDialTimeout     = 15 * time.Second
	quicDialTimeout      = 20 * time.Second
	firstAcceptTimeout   = 25 * time.Second
	reacceptTimeout      = 15 * time.Second
	sessionDeleteTimeout = 3 * time.Second
	maxFailedAttempts    = 3
	maxVanishedReceivers = 3
)

type authCheckReq struct {
	BaseURL        string `json:"baseURL"`
	ServerPassword string `json:"serverPassword"`
}

type authCheckResp struct {
	Authenticated    bool `json:"authenticated"`
	PasswordRequired bool `json:"passwordRequired"`
}

type sendReq struct {
	BaseURL        string   `json:"baseURL"`
	ServerPassword string   `json:"serverPassword"`
	Paths          []string `json:"paths,omitempty"`
	Text           string   `json:"text,omitempty"`
	Password       string   `json:"password,omitempty"`
	DeviceName     string   `json:"deviceName,omitempty"`
}

type recvReq struct {
	BaseURL        string `json:"baseURL"`
	ServerPassword string `json:"serverPassword"`
	Code           string `json:"code"`
	DestDir        string `json:"destDir"`
	Password       string `json:"password,omitempty"`
	DeviceName     string `json:"deviceName,omitempty"`
	AutoAccept     bool   `json:"autoAccept,omitempty"`
	Overwrite      bool   `json:"overwrite,omitempty"`
}

type wasmEvent struct {
	Type          string   `json:"type"`
	Phase         string   `json:"phase,omitempty"`
	Code          string   `json:"code,omitempty"`
	ShareURL      string   `json:"shareUrl,omitempty"`
	QRSVG         string   `json:"qrSvg,omitempty"`
	DisplayName   string   `json:"displayName,omitempty"`
	Peer          string   `json:"peer,omitempty"`
	Route         string   `json:"route,omitempty"`
	Message       string   `json:"message,omitempty"`
	IsText        bool     `json:"isText,omitempty"`
	Text          string   `json:"text,omitempty"`
	DestDir       string   `json:"destDir,omitempty"`
	Files         []string `json:"files,omitempty"`
	Bytes         uint64   `json:"bytes,omitempty"`
	TotalBytes    uint64   `json:"totalBytes,omitempty"`
	TotalFiles    int      `json:"totalFiles,omitempty"`
	VerifiedFiles int      `json:"verifiedFiles,omitempty"`
}

type offerFile struct {
	Path   string `json:"path"`
	Size   uint64 `json:"size"`
	Status string `json:"status"`
}

type offerPayload struct {
	Peer        string      `json:"peer"`
	DisplayName string      `json:"displayName"`
	Route       string      `json:"route"`
	IsText      bool        `json:"isText"`
	HasPassword bool        `json:"hasPassword"`
	FileCount   int         `json:"fileCount"`
	TotalBytes  uint64      `json:"totalBytes"`
	Files       []offerFile `json:"files,omitempty"`
}

var (
	sessionsMu sync.Mutex
	sessions   = make(map[int64]context.CancelFunc)
)

func registerSession(id int64) (context.Context, func()) {
	ctx, cancel := context.WithCancel(context.Background())
	sessionsMu.Lock()
	if prev, ok := sessions[id]; ok {
		prev()
	}
	sessions[id] = cancel
	sessionsMu.Unlock()
	cleanup := func() {
		sessionsMu.Lock()
		delete(sessions, id)
		sessionsMu.Unlock()
		cancel()
	}
	return ctx, cleanup
}

func cancelSession(id int64) {
	sessionsMu.Lock()
	cancel, ok := sessions[id]
	sessionsMu.Unlock()
	if ok {
		cancel()
	}
}

func sanitizeDisplay(s string, maxRunes int) string {
	var b strings.Builder
	count := 0
	for _, r := range strings.TrimSpace(s) {
		if count >= maxRunes {
			b.WriteRune('…')
			break
		}
		if unicode.IsControl(r) {
			continue
		}
		b.WriteRune(r)
		count++
	}
	return b.String()
}

func deviceNameOrDefault(name string) string {
	s := sanitizeDisplay(name, 64)
	if s != "" {
		return s
	}
	return "Web browser"
}

func renderQRSVG(payload string) (string, error) {
	grid, err := qrcode.EncodeQRMatrix(payload)
	if err != nil {
		return "", err
	}
	n := len(grid)
	const quiet = 3
	total := n + quiet*2
	var sb strings.Builder
	sb.Grow(total * 36)
	fmt.Fprintf(&sb, `<svg class="qr-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" shape-rendering="crispEdges" role="img" aria-label="QR code">`, total, total)
	fmt.Fprintf(&sb, `<rect width="%d" height="%d" fill="#FFFFFF" stroke="none" style="fill:#FFFFFF;stroke:none"/>`, total, total)
	sb.WriteString(`<path fill="#0B0D10" stroke="none" style="fill:#0B0D10;stroke:none" d="`)
	for y := range n {
		x := 0
		for x < n {
			if !grid[y][x] {
				x++
				continue
			}
			run := 1
			for x+run < n && grid[y][x+run] {
				run++
			}
			fmt.Fprintf(&sb, "M%d %dh%dv1h-%dz", x+quiet, y+quiet, run, run)
			x += run
		}
	}
	sb.WriteString(`"/></svg>`)
	return sb.String(), nil
}

func friendlyError(err error) string {
	if err == nil {
		return ""
	}
	switch {
	case errors.Is(err, context.Canceled):
		return "Transfer cancelled."
	case errors.Is(err, fserrors.ErrServerAuthRequired):
		return "Invalid server password."
	case errors.Is(err, fserrors.ErrInvalidCodeFormat):
		return "Invalid share code. Check the 3-4-3 code and try again."
	case errors.Is(err, fserrors.ErrCodeNotFound):
		return "No active sender found for this code."
	case errors.Is(err, fserrors.ErrCodeAlreadyClaimed):
		return "This share code was already claimed by another receiver."
	case errors.Is(err, fserrors.ErrSessionExpired):
		return "The share code expired before a receiver connected."
	case errors.Is(err, fserrors.ErrPeerAuthFailed):
		return "Cryptographic verification failed (share code mismatch)."
	case errors.Is(err, fserrors.ErrTooManyPairingFailures):
		return "Too many failed verification attempts. Generate a new code."
	case errors.Is(err, fserrors.ErrPasswordRequired):
		return "This transfer requires a passphrase."
	case errors.Is(err, fserrors.ErrWrongPassword):
		return "Incorrect transfer passphrase."
	case errors.Is(err, fserrors.ErrReceiverDeclined):
		return "The receiver declined the transfer."
	case errors.Is(err, fserrors.ErrPeerCancelled):
		return "The other device cancelled the transfer."
	case errors.Is(err, fserrors.ErrRateLimited):
		return "Rate limit reached on the server. Wait a moment and try again."
	case errors.Is(err, fserrors.ErrRelayCapHit):
		return err.Error()
	case errors.Is(err, fserrors.ErrRelayBudgetExhausted):
		return "The relay server daily transfer budget is exhausted."
	case errors.Is(err, fserrors.ErrRelayIdleTimeout):
		return "The relay connection timed out due to inactivity."
	case errors.Is(err, fserrors.ErrHashMismatch):
		return "BLAKE3 integrity check failed."
	default:
		return err.Error()
	}
}

func emitEvent(fn js.Value, ev wasmEvent) {
	if fn.IsUndefined() || fn.IsNull() {
		return
	}
	b, err := json.Marshal(ev)
	if err != nil {
		return
	}
	fn.Invoke(string(b))
}

func awaitJSPromise(ctx context.Context, promise js.Value) (js.Value, error) {
	if promise.IsUndefined() || promise.IsNull() || promise.Get("then").IsUndefined() {
		return promise, nil
	}
	type outcome struct {
		val js.Value
		err error
	}
	ch := make(chan outcome, 1)
	onResolve := js.FuncOf(func(_ js.Value, args []js.Value) any {
		var v js.Value
		if len(args) > 0 {
			v = args[0]
		}
		ch <- outcome{val: v}
		return nil
	})
	defer onResolve.Release()
	onReject := js.FuncOf(func(_ js.Value, args []js.Value) any {
		msg := "operation rejected"
		if len(args) > 0 && !args[0].IsUndefined() && !args[0].IsNull() {
			if m := args[0].Get("message"); !m.IsUndefined() {
				msg = m.String()
			} else {
				msg = args[0].String()
			}
		}
		ch <- outcome{err: errors.New(msg)}
		return nil
	})
	defer onReject.Release()
	promise.Call("then", onResolve, onReject)
	select {
	case <-ctx.Done():
		return js.Undefined(), ctx.Err()
	case res := <-ch:
		return res.val, res.err
	}
}

func dialBrowserRelay(ctx context.Context, sig *signaling.Client, sessionID, roleToken string) (*relay.Conn, error) {
	allocCtx, cancelAlloc := context.WithTimeout(ctx, relayDialTimeout)
	defer cancelAlloc()
	alloc, err := sig.AllocateRelay(allocCtx, sessionID, roleToken)
	if err != nil {
		return nil, err
	}
	if alloc.BudgetExhausted {
		return nil, fserrors.ErrRelayBudgetExhausted
	}
	if alloc.ForwardingDisabled || !alloc.TCPFallback {
		return nil, fmt.Errorf("%w: WebSocket relay is not enabled on this server", fserrors.ErrConnectFailed)
	}
	tok, err := relay.ParseToken(alloc.SessionToken)
	if err != nil {
		return nil, fmt.Errorf("%w: invalid relay token: %v", fserrors.ErrConnectFailed, err)
	}
	wsURL, hdr := sig.RelayWSEndpoint(sessionID, roleToken)
	var subprotos []string
	if alloc.WSTicket != "" {
		subprotos = []string{relay.WSSubprotocol, relay.WSTicketSubprotocolPrefix + alloc.WSTicket}
		hdr = nil
	}
	dialCtx, cancelDial := context.WithTimeout(ctx, relayDialTimeout)
	defer cancelDial()
	link, err := relay.ConnectWSWithSubprotocols(dialCtx, wsURL, hdr, subprotos)
	if err != nil {
		var statusErr *relay.HTTPStatusError
		if errors.As(err, &statusErr) && statusErr.Code == 401 {
			return nil, fserrors.ErrServerAuthRequired
		}
		return nil, fmt.Errorf("%w: %v", fserrors.ErrConnectFailed, err)
	}
	rc, err := link.Register(dialCtx, tok, relay.PeerIDFor(roleToken))
	if err != nil {
		link.Close()
		return nil, fmt.Errorf("%w: %v", fserrors.ErrConnectFailed, err)
	}
	return rc, nil
}

func classifyRelayDrop(ctx context.Context, client *signaling.Client, sessionID, roleToken string, runErr error) error {
	if runErr == nil {
		return nil
	}
	probeCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	status, err := client.RelayStatus(probeCtx, sessionID, roleToken)
	if err != nil || status == nil || status.State != "evicted" {
		_ = ctx
		return runErr
	}
	switch status.Reason {
	case relay.ReasonCapHit:
		if status.LimitBytes > 0 {
			return fmt.Errorf("%w: Server limit: %s on the wire",
				fserrors.ErrRelayCapHit, uxlog.HumanBytes(conv.Int64(status.LimitBytes)))
		}
		return fserrors.ErrRelayCapHit
	case relay.ReasonBudgetHit:
		return fserrors.ErrRelayBudgetExhausted
	case relay.ReasonIdle:
		return fserrors.ErrRelayIdleTimeout
	}
	return runErr
}

func publishRelayChoice(ctx context.Context, sig *signaling.Client, sessionID, roleToken string) {
	pctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	_ = sig.PushCandidates(pctx, sessionID, roleToken, []string{"fsend-path relay"})
}

func watchSessionGone(ctx context.Context, sig *signaling.Client, sessionID, roleToken string, onGone func()) {
	t := time.NewTicker(400 * time.Millisecond)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		_, err := sig.PullCandidates(ctx, sessionID, roleToken, 0)
		if errors.Is(err, fserrors.ErrCodeNotFound) {
			onGone()
			return
		}
	}
}

func runSend(ctx context.Context, req sendReq, onEvent js.Value) error {
	baseURL := strings.TrimRight(strings.TrimSpace(req.BaseURL), "/")
	if baseURL == "" {
		return errors.New("missing server URL")
	}

	var (
		mode        wire.TransferMode
		sources     []transfer.Source
		isText      bool
		displayName string
		totalFiles  int
		totalBytes  uint64
	)

	switch {
	case req.Text != "" && len(req.Paths) == 0:
		mode = wire.ModeStream
		isText = true
		displayName = "text"
		totalBytes = uint64(len(req.Text))
	case len(req.Paths) > 0:
		mode = wire.ModeFiles
		walked, err := transfer.Walk(req.Paths, nil, transfer.LinkSkip)
		if err != nil {
			return err
		}
		sources = walked
		var firstFile string
		for _, s := range sources {
			if s.Entry.Type != wire.EntryDir {
				totalFiles++
				totalBytes += s.Entry.Size
				if firstFile == "" {
					firstFile = filepath.Base(s.Entry.RelativePath)
				}
			}
		}
		if totalFiles == 1 {
			displayName = firstFile
		} else {
			displayName = fmt.Sprintf("%d files", totalFiles)
		}
	default:
		return errors.New("choose at least one file or enter text to send")
	}

	shareCode, err := codepkg.Generate()
	if err != nil {
		return fmt.Errorf("generating code: %w", err)
	}

	sig := signaling.New(baseURL, version.Version).WithPassword(strings.TrimRight(req.ServerPassword, "\r\n"))

	shareURL := baseURL + "/#" + shareCode
	qrSVG, _ := renderQRSVG(shareURL)

	ttlTimer := time.NewTimer(pairTTL)
	defer ttlTimer.Stop()

	failStrikes := 0
	chargeStrike := func() bool {
		failStrikes++
		return failStrikes >= maxFailedAttempts
	}

	vanished := 0
	emittedCode := false

	for {
		created, err := sig.Create(ctx, shareCode)
		if err != nil {
			return err
		}
		consumed := false
		endSession := func() {
			dctx, cancel := context.WithTimeout(context.Background(), sessionDeleteTimeout)
			defer cancel()
			if consumed {
				_ = sig.Consume(dctx, created.SessionID, created.RoleToken)
				return
			}
			_ = sig.Delete(dctx, created.SessionID, created.RoleToken)
		}

		if !emittedCode {
			emittedCode = true
			emitEvent(onEvent, wasmEvent{
				Type:        "code",
				Phase:       "waiting",
				Code:        shareCode,
				ShareURL:    shareURL,
				QRSVG:       qrSVG,
				DisplayName: displayName,
				TotalFiles:  totalFiles,
				TotalBytes:  totalBytes,
			})
		}

		paired := false
		for !paired {
			select {
			case <-ctx.Done():
				endSession()
				return ctx.Err()
			case <-ttlTimer.C:
				endSession()
				return fserrors.ErrSessionExpired
			default:
			}
			waitResp, werr := sig.Wait(ctx, shareCode)
			if errors.Is(werr, fserrors.ErrSessionExpired) && ctx.Err() == nil {
				break
			}
			if werr != nil {
				endSession()
				return werr
			}
			if waitResp != nil {
				paired = true
			}
		}
		if !paired {
			continue
		}

		publishRelayChoice(ctx, sig, created.SessionID, created.RoleToken)

		rc, rerr := dialBrowserRelay(ctx, sig, created.SessionID, created.RoleToken)
		if rerr != nil {
			endSession()
			return rerr
		}

		tlsCfg, terr := quicconn.SenderTLSConfig()
		if terr != nil {
			_ = rc.Close()
			endSession()
			return terr
		}
		tr := quicconn.NewTransport(rc)
		qln, lerr := tr.Listen(tlsCfg, quicconn.QuicConfig())
		if lerr != nil {
			_ = tr.Close()
			_ = rc.Close()
			endSession()
			return lerr
		}
		ln := quicconn.NewListener(qln, shareCode)
		teardown := func() {
			_ = ln.Close()
			_ = tr.Close()
			_ = rc.Close()
		}

		acceptCtx, cancelAccept := context.WithTimeout(ctx, firstAcceptTimeout)
		watchDone := make(chan struct{})
		go func() {
			defer close(watchDone)
			watchSessionGone(acceptCtx, sig, created.SessionID, created.RoleToken, cancelAccept)
		}()

		var firstRes *quicconn.AcceptResult
		var acceptErr error
		for {
			res, aerr := ln.Accept(acceptCtx)
			if aerr == nil {
				firstRes = res
				break
			}
			if errors.Is(aerr, quicconn.ErrHandshakeFailed) {
				if errors.Is(aerr, fserrors.ErrPeerAuthFailed) && !errors.Is(aerr, quicconn.ErrMalformedPake) {
					if chargeStrike() {
						acceptErr = fserrors.ErrTooManyPairingFailures
						break
					}
				}
				continue
			}
			acceptErr = aerr
			break
		}
		cancelAccept()
		<-watchDone

		if acceptErr != nil {
			teardown()
			endSession()
			if errors.Is(acceptErr, fserrors.ErrTooManyPairingFailures) || ctx.Err() != nil {
				return acceptErr
			}
			if vanished < maxVanishedReceivers {
				vanished++
				continue
			}
			return acceptErr
		}

		consumed = true
		defer teardown()
		defer endSession()

		if len(firstRes.Streams.Binding) > 0 {
			ln.SetSecret(string(firstRes.Streams.Binding))
		}

		const route = "relay"
		emitEvent(onEvent, wasmEvent{
			Type:  "status",
			Phase: "paired",
			Route: route,
		})

		var progMu sync.Mutex
		perFile := make(map[uint32]uint64)
		var lastEmit time.Time
		peerName := ""
		verifiedCount := 0

		recordProgress := func(idx uint32, sent uint64, force bool) {
			progMu.Lock()
			perFile[idx] = sent
			now := time.Now()
			if !force && !lastEmit.IsZero() && now.Sub(lastEmit) < wasmProgressInterval {
				progMu.Unlock()
				return
			}
			lastEmit = now
			var sum uint64
			for _, v := range perFile {
				sum += v
			}
			peer := peerName
			progMu.Unlock()
			emitEvent(onEvent, wasmEvent{
				Type:       "progress",
				Phase:      "transferring",
				Peer:       peer,
				Route:      route,
				Bytes:      sum,
				TotalBytes: totalBytes,
			})
		}

		retryOpts := retry.Options{}
		if mode == wire.ModeStream {
			retryOpts.Attempts = 1
		}

		current := firstRes
		sendErr := retry.WithBackoff(ctx, retryOpts, retry.IsTransient, func(attempt int) error {
			if attempt > 1 {
				progMu.Lock()
				clear(perFile)
				lastEmit = time.Time{}
				progMu.Unlock()
			}
			if current == nil {
				rctx, rcancel := context.WithTimeout(ctx, reacceptTimeout)
				defer rcancel()
				res, rerr := ln.Accept(rctx)
				if rerr != nil {
					return rerr
				}
				current = res
			}
			res := current
			current = nil
			defer func() {
				if ctx.Err() != nil {
					res.Cancel()
					return
				}
				res.Close()
			}()

			var connCtx context.Context
			if res.Conn != nil {
				connCtx = res.Conn.Context()
			}

			var streamReader *strings.Reader
			if mode == wire.ModeStream {
				streamReader = strings.NewReader(req.Text)
			}

			return transfer.Send(ctx, &res.Streams, transfer.SendOptions{
				Conn:          connCtx,
				Hostname:      deviceNameOrDefault(req.DeviceName),
				OS:            "web",
				ClientVersion: version.Version,
				Mode:          mode,
				Sources:       sources,
				Stream:        streamReader,
				IsText:        isText,
				DisplayName:   displayName,
				Password:      req.Password,
				ProgressFn: func(idx uint32, b uint64) {
					recordProgress(idx, b, b > 0 && b == totalBytes)
				},
				OnResume: func(idx uint32, offset, _ uint64) {
					recordProgress(idx, offset, true)
				},
				OnPeer: func(host string, accepted bool) {
					peerName = sanitizeDisplay(host, 128)
					phase := "awaiting_accept"
					if !accepted {
						phase = "declined"
					}
					emitEvent(onEvent, wasmEvent{
						Type:  "status",
						Phase: phase,
						Peer:  peerName,
						Route: route,
					})
				},
				OnAccepted: func() {
					emitEvent(onEvent, wasmEvent{
						Type:  "status",
						Phase: "transferring",
						Peer:  peerName,
						Route: route,
					})
				},
				OnPasswordFail: chargeStrike,
				OnVerified: func(n int) {
					verifiedCount = n
				},
			})
		})
		if sendErr != nil {
			return classifyRelayDrop(ctx, sig, created.SessionID, created.RoleToken, sendErr)
		}

		emitEvent(onEvent, wasmEvent{
			Type:          "done",
			Phase:         "completed",
			Peer:          peerName,
			Route:         route,
			IsText:        isText,
			Bytes:         totalBytes,
			TotalBytes:    totalBytes,
			TotalFiles:    totalFiles,
			VerifiedFiles: verifiedCount,
		})
		return nil
	}
}

func joinWithRetry(ctx context.Context, sig *signaling.Client, codeStr string) (*server.JoinSessionResponse, error) {
	deadline := time.Now().Add(joinRetryBudget)
	delay := 500 * time.Millisecond
	var lastRetryable error
	for {
		joined, err := sig.Join(ctx, codeStr)
		if err == nil {
			return joined, nil
		}
		if lastRetryable != nil && errors.Is(err, fserrors.ErrRateLimited) {
			return nil, lastRetryable
		}
		if !errors.Is(err, fserrors.ErrCodeNotFound) || time.Now().After(deadline) {
			return nil, err
		}
		lastRetryable = err
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(delay):
		}
		if delay < 2*time.Second {
			delay *= 2
		}
	}
}

func runReceive(ctx context.Context, req recvReq, onEvent, onOffer, onPassword js.Value) error {
	baseURL := strings.TrimRight(strings.TrimSpace(req.BaseURL), "/")
	if baseURL == "" {
		return errors.New("missing server URL")
	}
	normalizedCode := strings.ToLower(strings.TrimSpace(req.Code))
	if err := codepkg.Validate(normalizedCode); err != nil {
		return fserrors.ErrInvalidCodeFormat
	}
	destDir := strings.TrimSpace(req.DestDir)
	if destDir == "" {
		destDir = "/recv"
	}
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		return fmt.Errorf("preparing receive storage: %w", err)
	}

	emitEvent(onEvent, wasmEvent{
		Type:  "status",
		Phase: "connecting",
		Code:  normalizedCode,
	})

	sig := signaling.New(baseURL, version.Version).WithPassword(strings.TrimRight(req.ServerPassword, "\r\n"))
	joined, err := joinWithRetry(ctx, sig, normalizedCode)
	if err != nil {
		return err
	}
	leaveOnEarlyFail := true
	defer func() {
		if leaveOnEarlyFail {
			dctx, cancel := context.WithTimeout(context.Background(), sessionDeleteTimeout)
			defer cancel()
			_ = sig.Delete(dctx, joined.SessionID, joined.RoleToken)
		}
	}()

	publishRelayChoice(ctx, sig, joined.SessionID, joined.RoleToken)

	rc, err := dialBrowserRelay(ctx, sig, joined.SessionID, joined.RoleToken)
	if err != nil {
		return err
	}
	defer func() { _ = rc.Close() }()

	tr := quicconn.NewTransport(rc)
	defer func() { _ = tr.Close() }()

	dialOne := func(secret string) (*quicconn.AcceptResult, error) {
		dctx, cancel := context.WithTimeout(ctx, quicDialTimeout)
		defer cancel()
		qc, derr := tr.Dial(dctx, relay.SyntheticPeer, quicconn.ReceiverTLSConfig(), quicconn.QuicConfig())
		if derr != nil {
			return nil, fmt.Errorf("QUIC dial: %w", derr)
		}
		return quicconn.ReceiverHandshakeOver(ctx, tr, qc, secret)
	}

	const route = "relay"
	secret := normalizedCode

	var stateMu sync.Mutex
	perFile := make(map[uint32]uint64)
	var savedFiles []string
	var lastEmit time.Time
	var totalOffered uint64
	var peerName string
	var incomingIsText bool
	verifiedFiles := 0

	isTransient := func(err error) bool {
		if errors.Is(err, quicconn.ErrUnconfirmed) || errors.Is(err, fserrors.ErrPeerAuthFailed) {
			return false
		}
		return retry.IsTransient(err)
	}

	recvErr := retry.WithBackoff(ctx, retry.Options{}, isTransient, func(attempt int) error {
		if attempt > 1 {
			stateMu.Lock()
			clear(perFile)
			lastEmit = time.Time{}
			stateMu.Unlock()
		}
		res, derr := dialOne(secret)
		if derr != nil {
			return derr
		}
		defer res.Close()
		leaveOnEarlyFail = false
		if len(res.Streams.Binding) > 0 {
			secret = string(res.Streams.Binding)
		}

		emitEvent(onEvent, wasmEvent{
			Type:  "status",
			Phase: "paired",
			Route: route,
		})

		connCtx, stop := context.WithCancel(ctx)
		defer stop()
		if res.Conn != nil {
			defer context.AfterFunc(res.Conn.Context(), stop)()
		}

		conflictPolicy := transfer.ConflictRename
		if req.Overwrite {
			conflictPolicy = transfer.ConflictReplace
		}

		var promptPassFn func(int) (string, error)
		if !onPassword.IsUndefined() && !onPassword.IsNull() {
			promptPassFn = func(passAttempt int) (string, error) {
				val, perr := awaitJSPromise(connCtx, onPassword.Invoke(passAttempt))
				if perr != nil {
					return "", perr
				}
				if val.IsUndefined() || val.IsNull() {
					return "", context.Canceled
				}
				return val.String(), nil
			}
		}

		err := transfer.Recv(connCtx, &res.Streams, transfer.RecvOptions{
			Hostname:      deviceNameOrDefault(req.DeviceName),
			OS:            "web",
			ClientVersion: version.Version,
			TargetDir:     destDir,
			Conflict:      conflictPolicy,
			Overwrite:     req.Overwrite,
			Password:      req.Password,
			PromptPass:    promptPassFn,
			Accept: func(hello wire.SenderHello, summary transfer.ClassifySummary) bool {
				peer := sanitizeDisplay(hello.Hostname, 128)
				disp := sanitizeDisplay(hello.DisplayName, 128)
				isTxt := hello.Mode == wire.ModeStream && hello.IsText
				stateMu.Lock()
				peerName = peer
				incomingIsText = isTxt
				totalOffered = summary.BytesToRecv
				stateMu.Unlock()

				if req.AutoAccept || onOffer.IsUndefined() || onOffer.IsNull() {
					emitEvent(onEvent, wasmEvent{
						Type:        "status",
						Phase:       "transferring",
						Peer:        peer,
						Route:       route,
						DisplayName: disp,
						TotalFiles:  len(summary.Files),
						TotalBytes:  summary.BytesToRecv,
					})
					return true
				}

				files := make([]offerFile, 0, min(len(summary.Files), 64))
				for i := 0; i < len(summary.Files) && i < 64; i++ {
					sf := summary.Files[i]
					files = append(files, offerFile{
						Path:   sanitizeDisplay(sf.RelativePath, 180),
						Size:   sf.Size,
						Status: sf.Status,
					})
				}
				offer := offerPayload{
					Peer:        peer,
					DisplayName: disp,
					Route:       route,
					IsText:      isTxt,
					HasPassword: hello.HasPassword,
					FileCount:   len(summary.Files),
					TotalBytes:  summary.BytesToRecv,
					Files:       files,
				}
				b, merr := json.Marshal(offer)
				if merr != nil {
					return false
				}
				val, aerr := awaitJSPromise(connCtx, onOffer.Invoke(string(b)))
				ok := aerr == nil && val.Truthy()
				if ok {
					emitEvent(onEvent, wasmEvent{
						Type:        "status",
						Phase:       "transferring",
						Peer:        peer,
						Route:       route,
						DisplayName: disp,
						TotalFiles:  len(summary.Files),
						TotalBytes:  summary.BytesToRecv,
					})
				}
				return ok
			},
			ProgressFn: func(idx uint32, written uint64) {
				stateMu.Lock()
				perFile[idx] = written
				now := time.Now()
				if !lastEmit.IsZero() && now.Sub(lastEmit) < wasmProgressInterval {
					stateMu.Unlock()
					return
				}
				lastEmit = now
				var sum uint64
				for _, v := range perFile {
					sum += v
				}
				tot := totalOffered
				peer := peerName
				stateMu.Unlock()
				emitEvent(onEvent, wasmEvent{
					Type:       "progress",
					Phase:      "transferring",
					Peer:       peer,
					Route:      route,
					Bytes:      sum,
					TotalBytes: tot,
				})
			},
			OnFileDone: func(savedPath, _ string) {
				stateMu.Lock()
				savedFiles = append(savedFiles, savedPath)
				stateMu.Unlock()
			},
			OnFileVerified: func(_ uint32) {
				stateMu.Lock()
				verifiedFiles++
				stateMu.Unlock()
			},
		})
		if err != nil && quicconn.IsCancelClose(err) {
			return fserrors.ErrPeerCancelled
		}
		return err
	})
	if recvErr != nil {
		return classifyRelayDrop(ctx, sig, joined.SessionID, joined.RoleToken, recvErr)
	}

	stateMu.Lock()
	filesCopy := append([]string(nil), savedFiles...)
	isText := incomingIsText
	peer := peerName
	tot := totalOffered
	verified := verifiedFiles
	stateMu.Unlock()

	textPayload := ""
	var totalWritten uint64
	for _, p := range filesCopy {
		if st, serr := os.Stat(p); serr == nil && st.Size() >= 0 {
			totalWritten += uint64(st.Size())
		}
	}
	if tot == 0 {
		tot = totalWritten
	}
	if isText && len(filesCopy) == 1 {
		if data, rerr := os.ReadFile(filesCopy[0]); rerr == nil && len(data) <= maxInlineTextBytes {
			textPayload = string(data)
		}
	}

	emitEvent(onEvent, wasmEvent{
		Type:          "done",
		Phase:         "completed",
		Peer:          peer,
		Route:         route,
		DestDir:       destDir,
		Files:         filesCopy,
		IsText:        isText,
		Text:          textPayload,
		Bytes:         tot,
		TotalBytes:    tot,
		TotalFiles:    len(filesCopy),
		VerifiedFiles: verified,
	})
	return nil
}

func main() {
	api := js.Global().Get("Object").New()

	api.Set("version", js.FuncOf(func(_ js.Value, _ []js.Value) any {
		return version.String()
	}))

	api.Set("validateCode", js.FuncOf(func(_ js.Value, args []js.Value) any {
		if len(args) < 1 {
			return false
		}
		c := strings.ToLower(strings.TrimSpace(args[0].String()))
		return codepkg.Validate(c) == nil
	}))

	api.Set("parseQRPayload", js.FuncOf(func(_ js.Value, args []js.Value) any {
		if len(args) < 1 {
			return `{"ok":false,"error":"missing payload"}`
		}
		c, srv, loc, err := qrcode.ParseQRPayload(args[0].String())
		if err != nil {
			b, _ := json.Marshal(map[string]any{"ok": false, "error": err.Error()})
			return string(b)
		}
		b, _ := json.Marshal(map[string]any{
			"ok":        true,
			"code":      c,
			"server":    srv,
			"localOnly": loc,
		})
		return string(b)
	}))

	api.Set("encodeQRSVG", js.FuncOf(func(_ js.Value, args []js.Value) any {
		if len(args) < 1 {
			return ""
		}
		svg, err := renderQRSVG(args[0].String())
		if err != nil {
			return ""
		}
		return svg
	}))

	api.Set("cancelSession", js.FuncOf(func(_ js.Value, args []js.Value) any {
		if len(args) >= 1 {
			id, err := strconv.ParseInt(fmt.Sprint(args[0]), 10, 64)
			if err == nil {
				cancelSession(id)
			}
		}
		return nil
	}))

	api.Set("checkAuth", js.FuncOf(func(_ js.Value, args []js.Value) any {
		if len(args) < 3 {
			return nil
		}
		reqJSON := args[0].String()
		resolveFn := args[1]
		rejectFn := args[2]
		go func() {
			var req authCheckReq
			if err := json.Unmarshal([]byte(reqJSON), &req); err != nil {
				rejectFn.Invoke("Invalid request.")
				return
			}
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			sig := signaling.New(req.BaseURL, version.Version).WithPassword(strings.TrimRight(req.ServerPassword, "\r\n"))
			resp, err := sig.CheckAuth(ctx)
			if err != nil {
				rejectFn.Invoke(friendlyError(err))
				return
			}
			b, _ := json.Marshal(authCheckResp{
				Authenticated:    resp.Authenticated,
				PasswordRequired: resp.PasswordRequired,
			})
			resolveFn.Invoke(string(b))
		}()
		return nil
	}))

	api.Set("startSend", js.FuncOf(func(_ js.Value, args []js.Value) any {
		if len(args) < 5 {
			return nil
		}
		sessionID, _ := strconv.ParseInt(fmt.Sprint(args[0]), 10, 64)
		reqJSON := args[1].String()
		onEvent := args[2]
		resolveFn := args[3]
		rejectFn := args[4]
		go func() {
			var req sendReq
			if err := json.Unmarshal([]byte(reqJSON), &req); err != nil {
				rejectFn.Invoke("Invalid send request.")
				return
			}
			ctx, cleanup := registerSession(sessionID)
			defer cleanup()
			if err := runSend(ctx, req, onEvent); err != nil {
				rejectFn.Invoke(friendlyError(err))
				return
			}
			resolveFn.Invoke(true)
		}()
		return nil
	}))

	api.Set("startReceive", js.FuncOf(func(_ js.Value, args []js.Value) any {
		if len(args) < 7 {
			return nil
		}
		sessionID, _ := strconv.ParseInt(fmt.Sprint(args[0]), 10, 64)
		reqJSON := args[1].String()
		onEvent := args[2]
		onOffer := args[3]
		onPassword := args[4]
		resolveFn := args[5]
		rejectFn := args[6]
		go func() {
			var req recvReq
			if err := json.Unmarshal([]byte(reqJSON), &req); err != nil {
				rejectFn.Invoke("Invalid receive request.")
				return
			}
			ctx, cleanup := registerSession(sessionID)
			defer cleanup()
			if err := runReceive(ctx, req, onEvent, onOffer, onPassword); err != nil {
				rejectFn.Invoke(friendlyError(err))
				return
			}
			resolveFn.Invoke(true)
		}()
		return nil
	}))

	js.Global().Set("__fsendWasm", api)
	select {}
}

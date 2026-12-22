package main

import (
	"bufio"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

// The volary reads its provisioning document at boot the way it would in a
// cloud: EC2 IMDSv2 at 169.254.169.254:80. Here that address exists only
// inside QEMU's private user network, and this answers it:
//
//	PUT /latest/api/token              -> a session token
//	GET /latest/user-data (with token) -> the provisioning document
//
// Anything else is 404; user-data without the token is 401. The guest is on
// the other end, so everything is bounded: 10 s per connection, 16 requests,
// 32 headers, 4 KiB per line and per body, 32 KiB in all. The volary seals the
// metadata address after its boot window.
//
// On macOS and Linux QEMU runs `volent _imds` once per connection on its
// stdin/stdout, so nothing listens on the host. QEMU for Windows cannot run a
// command there, so the log keeper serves it on a loopback port instead.

const (
	imdsDeadline = 10 * time.Second
	imdsMaxReq   = 16
	imdsMaxHdr   = 32
	imdsMaxLine  = 4096
	imdsMaxBody  = 4096
	imdsMaxTotal = 32768
)

func imdsForward() (string, error) {
	if runtime.GOOS != "windows" {
		exe, err := os.Executable()
		if err != nil {
			return "", err
		}
		if r, err := filepath.EvalSymlinks(exe); err == nil {
			exe = r
		}
		// QEMU splits this on ',' and on spaces.
		if strings.ContainsAny(exe, ", \t") {
			return "", fmt.Errorf("volent is installed at a path with spaces or ',' (%s); reinstall it with the one-line installer", exe)
		}
		return "cmd:" + exe + " _imds", nil
	}
	b, err := os.ReadFile(nodeFile("imds.port"))
	if err != nil {
		return "", fmt.Errorf("the metadata service did not start: %v", err)
	}
	return "tcp:127.0.0.1:" + strings.TrimSpace(string(b)), nil
}

// runIMDS: one connection on stdin/stdout, started by QEMU.
func runIMDS() error {
	dir := os.Getenv("VOLENT_NODE_DIR")
	if dir == "" {
		dir = getDirs().Node
	}
	serveIMDS(dir, struct {
		io.Reader
		io.Writer
	}{os.Stdin, os.Stdout}, time.Now().Add(imdsDeadline))
	return nil
}

func serveIMDSListener(dir string, l net.Listener) {
	sem := make(chan struct{}, 16)
	for {
		c, err := l.Accept()
		if err != nil {
			return
		}
		select {
		case sem <- struct{}{}:
			go func() {
				defer func() { <-sem; c.Close() }()
				dl := time.Now().Add(imdsDeadline)
				c.SetDeadline(dl)
				serveIMDS(dir, c, dl)
			}()
		default:
			c.Close()
		}
	}
}

func serveIMDS(dir string, rw io.ReadWriter, deadline time.Time) {
	sb, err := os.ReadFile(filepath.Join(dir, "imds-session"))
	if err != nil {
		return
	}
	session := strings.TrimSpace(string(sb))
	total := 0
	br := bufio.NewReaderSize(io.LimitReader(rw, imdsMaxTotal+1), imdsMaxLine+1)
	line := func() (string, bool) {
		if time.Now().After(deadline) {
			return "", false
		}
		s, err := br.ReadSlice('\n')
		if err != nil || len(s) > imdsMaxLine {
			return "", false
		}
		total += len(s)
		if total > imdsMaxTotal {
			return "", false
		}
		return strings.TrimRight(string(s), "\r\n"), true
	}
	reply := func(code int, reason, body string) {
		fmt.Fprintf(rw, "HTTP/1.1 %d %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n\r\n%s", code, reason, len(body), body)
	}
	for req := 0; ; {
		l, okk := line()
		if !okk {
			return
		}
		if l == "" {
			continue
		}
		if req++; req > imdsMaxReq {
			return
		}
		f := strings.SplitN(l, " ", 3)
		if len(f) < 2 {
			return
		}
		method, path := f[0], f[1]
		length, token := 0, ""
		for h := 0; ; h++ {
			hl, okk := line()
			if !okk {
				return
			}
			if hl == "" {
				break
			}
			if h >= imdsMaxHdr {
				return
			}
			name, value, _ := strings.Cut(hl, ":")
			value = strings.TrimSpace(value)
			switch strings.ToLower(name) {
			case "content-length":
				n, err := strconv.Atoi(value)
				if err != nil || n < 0 || n > imdsMaxBody {
					return
				}
				length = n
			case "x-aws-ec2-metadata-token":
				token = value
			}
		}
		if length > 0 {
			total += length
			if total > imdsMaxTotal {
				return
			}
			if _, err := io.CopyN(io.Discard, br, int64(length)); err != nil {
				return
			}
		}
		switch method + " " + path {
		case "PUT /latest/api/token":
			reply(200, "OK", session)
		case "GET /latest/user-data":
			if token == session {
				ud, _ := os.ReadFile(filepath.Join(dir, "user-data"))
				reply(200, "OK", string(ud))
			} else {
				reply(401, "Unauthorized", "an IMDSv2 token is required")
			}
		default:
			reply(404, "Not Found", "no such metadata path")
		}
	}
}

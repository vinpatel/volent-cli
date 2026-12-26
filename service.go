package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

// The agent starts at every login, as you, with no admin rights:
//   macOS    a launchd agent in ~/Library/LaunchAgents
//   Linux    a systemd user service (the same unit the Omarchy plugin uses)
//   Windows  a per-user Run entry for volent-agent.exe (no console window)

const (
	launchdLabel = "dev.volent.agent"
	systemdUnit  = "volent-agent.service"
)

func selfExe() string {
	exe, _ := os.Executable()
	if r, err := filepath.EvalSymlinks(exe); err == nil {
		exe = r
	}
	return exe
}

func startAgent() error {
	exe := selfExe()
	home, _ := os.UserHomeDir()
	switch runtime.GOOS {
	case "darwin":
		dir := filepath.Join(home, "Library", "LaunchAgents")
		os.MkdirAll(dir, 0o755)
		plist := filepath.Join(dir, launchdLabel+".plist")
		logf := filepath.Join(getDirs().Root, "agent.log")
		body := fmt.Sprintf(`<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>%s</string>
  <key>ProgramArguments</key><array><string>%s</string><string>link-agent</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>15</integer>
  <key>AbandonProcessGroup</key><true/>
  <key>StandardErrorPath</key><string>%s</string>
  <key>StandardOutPath</key><string>%s</string>
</dict>
</plist>
`, launchdLabel, xmlEsc(exe), xmlEsc(logf), xmlEsc(logf))
		if err := os.WriteFile(plist, []byte(body), 0o644); err != nil {
			return err
		}
		dom := fmt.Sprintf("gui/%d", os.Getuid())
		exec.Command("launchctl", "bootout", dom+"/"+launchdLabel).Run()
		if out, err := exec.Command("launchctl", "bootstrap", dom, plist).CombinedOutput(); err != nil {
			return fmt.Errorf("launchctl: %v: %s", err, out)
		}
		ok("connected (starts at every login: %s)", launchdLabel)
		return nil
	case "linux":
		if exec.Command("systemctl", "--user", "show-environment").Run() == nil {
			cfg := os.Getenv("XDG_CONFIG_HOME")
			if cfg == "" {
				cfg = filepath.Join(home, ".config")
			}
			dir := filepath.Join(cfg, "systemd", "user")
			os.MkdirAll(dir, 0o755)
			unit := fmt.Sprintf(`[Unit]
Description=VOLENT: connects this machine to your account (outbound only)
After=network-online.target

[Service]
ExecStart="%s" link-agent
Restart=always
RestartSec=15
# The volary it starts must outlive an agent restart.
KillMode=process

[Install]
WantedBy=default.target
`, exe)
			if err := os.WriteFile(filepath.Join(dir, systemdUnit), []byte(unit), 0o644); err == nil {
				exec.Command("systemctl", "--user", "daemon-reload").Run()
				if exec.Command("systemctl", "--user", "enable", "--now", systemdUnit).Run() == nil {
					exec.Command("systemctl", "--user", "restart", systemdUnit).Run()
					ok("connected (starts at every login: %s)", systemdUnit)
					return nil
				}
			}
		}
	case "windows":
		agent := filepath.Join(filepath.Dir(exe), "volent-agent.exe")
		if _, err := os.Stat(agent); err != nil {
			agent = exe
		}
		val := `"` + agent + `" link-agent`
		if out, err := exec.Command("reg", "add", `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, "/v", "Volent", "/t", "REG_SZ", "/d", val, "/f").CombinedOutput(); err != nil {
			return fmt.Errorf("could not add the login entry: %v: %s", err, out)
		}
		if _, err := startDetached(agent, []string{"link-agent"}, filepath.Join(getDirs().Root, "agent.log"), nil); err != nil {
			return err
		}
		ok("connected (starts at every login)")
		return nil
	}
	// No service manager: run it in the background of this session.
	if _, err := startDetached(exe, []string{"link-agent"}, filepath.Join(getDirs().Root, "agent.log"), nil); err != nil {
		return err
	}
	ok("connected (until you log out; run volent link again after)")
	return nil
}

func removeLoginItem() {
	home, _ := os.UserHomeDir()
	switch runtime.GOOS {
	case "darwin":
		os.Remove(filepath.Join(home, "Library", "LaunchAgents", launchdLabel+".plist"))
	case "linux":
		cfg := os.Getenv("XDG_CONFIG_HOME")
		if cfg == "" {
			cfg = filepath.Join(home, ".config")
		}
		exec.Command("systemctl", "--user", "disable", systemdUnit).Run()
		os.Remove(filepath.Join(cfg, "systemd", "user", systemdUnit))
	case "windows":
		exec.Command("reg", "delete", `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, "/v", "Volent", "/f").Run()
	}
}

func stopAgent() {
	switch runtime.GOOS {
	case "darwin":
		exec.Command("launchctl", "bootout", fmt.Sprintf("gui/%d/%s", os.Getuid(), launchdLabel)).Run()
	case "linux":
		exec.Command("systemctl", "--user", "disable", "--now", systemdUnit).Run()
	case "windows":
		exec.Command("taskkill", "/F", "/IM", "volent-agent.exe").Run()
	}
	removeLoginItem()
	if b, err := os.ReadFile(filepath.Join(getDirs().Root, "agent.pid")); err == nil {
		if pid, _ := strconv.Atoi(strings.TrimSpace(string(b))); pid > 1 && procMatches(pid, "agent") {
			stopProcess(pid, 3*time.Second)
		}
	}
}

func xmlEsc(s string) string {
	r := strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;", `"`, "&quot;")
	return r.Replace(s)
}

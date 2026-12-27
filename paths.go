package main

import (
	"os"
	"path/filepath"
	"runtime"
)

// Where volent keeps things. Everything is under the user's own directories:
// volent never needs to write outside them.
//
//	images  verified images, kept between runs
//	node    the volary's node directory: its disk (vault, journal), kept
//	        until "volent reset" (see nodedir.go for --dir and attach)
//	link    the account link token (mode 600) and the Control URL
type dirs struct {
	Images string
	Node   string
	Root   string // holds node/, link, lock
}

func getDirs() dirs {
	home, _ := os.UserHomeDir()
	var data, state string
	switch runtime.GOOS {
	case "darwin":
		base := filepath.Join(home, "Library", "Application Support", "Volent")
		data, state = base, base
	case "windows":
		base := os.Getenv("LOCALAPPDATA")
		if base == "" {
			base = filepath.Join(home, "AppData", "Local")
		}
		base = filepath.Join(base, "Volent")
		data, state = base, base
	default: // the same places the Omarchy plugin uses
		data = os.Getenv("XDG_DATA_HOME")
		if data == "" {
			data = filepath.Join(home, ".local", "share")
		}
		state = os.Getenv("XDG_STATE_HOME")
		if state == "" {
			state = filepath.Join(home, ".local", "state")
		}
		data, state = filepath.Join(data, "volent"), filepath.Join(state, "volent")
	}
	d := dirs{
		Images: filepath.Join(data, "images"),
		Root:   state,
		Node:   resolveNodeDir(state),
	}
	if v := os.Getenv("VOLENT_IMAGES_DIR"); v != "" {
		d.Images = v
	}
	return d
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func osName() string {
	switch runtime.GOOS {
	case "darwin":
		return "macos"
	default:
		return runtime.GOOS
	}
}

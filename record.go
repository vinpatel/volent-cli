package main

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"regexp"
	"strings"
)

// Signed records: a volary's own statement of what it runs, signed with its
// identity key (ed25519) over the exact payload bytes. This program checks
// the signature itself (macOS's LibreSSL can't do ed25519), so the record
// needs no trust in Control, only in the volary's key:
//
//  1. the signature verifies over the decoded payload bytes;
//  2. payload.node.id is the signing key (the record names its own signer);
//  3. payload.nonce is the challenge this program made (a fresh record);
//  4. the key is the one first seen for this volary (kept in <config>/volent/nodes).

var reNonce = regexp.MustCompile(`^[0-9a-f]{2,128}$`)

func newNonce() string {
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return hex.EncodeToString(b)
}

type recordFacts struct {
	NodeID  string
	Nonce   string
	Product string
	Version string
	Profile string
	SBKeys  string
}

// verifyRecord checks steps 1-3 and returns what the record says.
func verifyRecord(raw []byte, wantNonce string) (recordFacts, error) {
	var env struct {
		Payload   string `json:"payload"`
		Signature struct {
			Alg       string `json:"alg"`
			PublicKey string `json:"public_key"`
			Value     string `json:"value"`
		} `json:"signature"`
	}
	if err := json.Unmarshal(raw, &env); err != nil || env.Payload == "" {
		return recordFacts{}, refuse("this is not a signed record.")
	}
	if env.Signature.Alg != "ed25519" {
		return recordFacts{}, refuse("the record is not signed with ed25519 (it says " + fmt.Sprintf("%q", env.Signature.Alg) + ").")
	}
	payload, err1 := base64.StdEncoding.DecodeString(env.Payload)
	pub, err2 := hex.DecodeString(env.Signature.PublicKey)
	sig, err3 := hex.DecodeString(env.Signature.Value)
	if err1 != nil || err2 != nil || err3 != nil || len(pub) != ed25519.PublicKeySize || len(sig) != ed25519.SignatureSize {
		return recordFacts{}, refuse("the record's payload, key or signature is malformed.")
	}
	if !ed25519.Verify(ed25519.PublicKey(pub), payload, sig) {
		return recordFacts{}, refuse("THE RECORD'S SIGNATURE DOES NOT VERIFY.", "It was changed after it was signed, or it was not signed by the key it names.")
	}
	var p struct {
		Nonce string `json:"nonce"`
		Node  struct {
			ID string `json:"id"`
		} `json:"node"`
		Image struct {
			Product string `json:"product"`
			Version string `json:"version"`
		} `json:"image"`
		Boot struct {
			Profile string `json:"profile"`
			SBKeys  string `json:"sb_key_provenance"`
		} `json:"boot"`
	}
	if err := json.Unmarshal(payload, &p); err != nil {
		return recordFacts{}, refuse("the signed payload is not readable.")
	}
	f := recordFacts{NodeID: strings.ToLower(p.Node.ID), Nonce: p.Nonce, Product: p.Image.Product,
		Version: p.Image.Version, Profile: p.Boot.Profile, SBKeys: p.Boot.SBKeys}
	if f.NodeID != strings.ToLower(env.Signature.PublicKey) {
		return f, refuse("THE RECORD WAS SIGNED BY A KEY OTHER THAN THE ONE IT NAMES AS ITS VOLARY.",
			"signed by "+shortSHA(strings.ToLower(env.Signature.PublicKey))+", names "+shortSHA(f.NodeID))
	}
	if wantNonce != "" && f.Nonce != strings.ToLower(wantNonce) {
		return f, refuse("THE RECORD WAS NOT MADE FOR THIS CHALLENGE.", "It may be an old copy replayed. Fetch a fresh one: volent record get")
	}
	return f, nil
}

// checkNode is step 4: trust on first use, per volary, loud on change.
func checkNode(volary, nodeID string) (first bool, err error) {
	known := map[string]string{}
	if b, err := os.ReadFile(cfgFile("nodes")); err == nil {
		json.Unmarshal(b, &known)
	}
	switch prev := known[volary]; {
	case prev == "":
		known[volary] = nodeID
		js, _ := json.Marshal(known)
		return true, writeCfg("nodes", string(js))
	case prev != nodeID:
		return false, refuse("THIS VOLARY'S IDENTITY KEY CHANGED.",
			"first seen "+shortSHA(prev)+", now "+shortSHA(nodeID)+".",
			"If you rebuilt or replaced "+volary+" on purpose, remove its line from "+cfgFile("nodes")+".",
			"Otherwise, do not trust this record.")
	}
	return false, nil
}

func cmdRecord(args []string) error {
	flag, rest := takeVolary(args)
	if len(rest) == 0 {
		return errors.New("usage: volent record get [-o FILE] | volent record verify FILE [--nonce HEX]  [--volary NAME]")
	}
	opt := func(name string) string {
		for i := 1; i+1 < len(rest); i++ {
			if rest[i] == name {
				return rest[i+1]
			}
		}
		return ""
	}
	switch rest[0] {
	case "get":
		c, err := newClient()
		if err != nil {
			return err
		}
		v, err := pickVolary(c, flag)
		if err != nil {
			return err
		}
		nonce := newNonce()
		raw, err := c.do("POST", vpath(v, "/records"), map[string]string{"nonce": nonce})
		if err != nil {
			return err
		}
		out := opt("-o")
		if out == "" {
			out = "volent-record-" + nonce[:8] + ".json"
		}
		// The exact bytes, as the volary signed and sent them.
		if err := os.WriteFile(out, raw, 0o644); err != nil {
			return err
		}
		os.WriteFile(out+".nonce", []byte(nonce+"\n"), 0o644)
		ok("saved %s's signed record to %s", bold(v), out)
		return showVerified(v, raw, nonce)
	case "verify":
		if len(rest) < 2 {
			return errors.New("usage: volent record verify FILE [--nonce HEX] [--volary NAME]")
		}
		raw, err := readCapped(rest[1], 4<<20)
		if err != nil {
			return err
		}
		nonce := opt("--nonce")
		if nonce == "" {
			if b, err := os.ReadFile(rest[1] + ".nonce"); err == nil {
				nonce = strings.TrimSpace(string(b))
			}
		}
		if nonce != "" && !reNonce.MatchString(strings.ToLower(nonce)) {
			return errors.New("--nonce must be the hex challenge the record was fetched with")
		}
		v := flag
		if v == "" {
			v = readCfg("volary")
		}
		return showVerified(v, raw, nonce)
	}
	return errors.New("usage: volent record get [-o FILE] | volent record verify FILE [--nonce HEX]")
}

func showVerified(volary string, raw []byte, nonce string) error {
	f, err := verifyRecord(raw, nonce)
	if err != nil {
		return err
	}
	ok("signature verifies (ed25519, checked here, not by Control)")
	ok("signed by the volary's own key %s", shortSHA(f.NodeID))
	if nonce != "" {
		ok("made for this challenge, so it is fresh")
	} else {
		warn("no challenge given: it may be an old copy (use --nonce, or volent record get)")
	}
	if volary != "" {
		first, err := checkNode(volary, f.NodeID)
		if err != nil {
			return err
		}
		if first {
			step("first record seen from %s: its key is remembered, and a change will be refused", volary)
		} else {
			ok("the same key as before for %s", volary)
		}
	}
	rows := [][2]string{{"runs", strings.TrimSpace(f.Product + " " + f.Version)}}
	if f.Profile != "" {
		rows = append(rows, [2]string{"start-up", strings.ReplaceAll(f.Profile, "_", " ")})
	}
	if strings.HasPrefix(f.SBKeys, "dev-only") {
		rows = append(rows, [2]string{"note", amber("preview image: signed with development keys")})
	}
	table(rows)
	return nil
}

// verify-record checks a volary's signed run record (GET /v1/system/attestation)
// with nothing but the Go standard library: no OpenSSL needed, so it works the
// same on macOS (whose LibreSSL has no ed25519), Linux and Windows.
//
//	verify-record [-nonce HEX] [-agents a,b] record.json
//
// Checks, in order:
//  1. the ed25519 signature over the exact payload bytes, by the key in the record;
//  2. the signing key is the node's own identity (payload.node.id);
//  3. if -nonce is given, the payload carries that nonce and says the verifier chose it;
//  4. each receipt document hashes to the digest inside the signed payload;
//  5. if -agents is given, each named agent has a journal chain head in the signed index.
//
// Prints what it checked and exits 0 only if every check passed.
package main

import (
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"strings"
)

type record struct {
	Payload   string `json:"payload"`
	Signature struct {
		Alg       string `json:"alg"`
		PublicKey string `json:"public_key"`
		Value     string `json:"value"`
	} `json:"signature"`
	Docs map[string]*string `json:"receipt_documents"`
}

func main() {
	nonce := flag.String("nonce", "", "the nonce you sent with ?nonce= (hex)")
	agents := flag.String("agents", "", "comma-separated agents whose journals must be covered")
	quiet := flag.Bool("q", false, "print only the verdict line")
	flag.Parse()
	if flag.NArg() != 1 {
		fmt.Fprintln(os.Stderr, "usage: verify-record [-nonce HEX] [-agents a,b] record.json")
		os.Exit(2)
	}
	raw, err := os.ReadFile(flag.Arg(0))
	if err != nil {
		fail(err.Error())
	}
	var r record
	if err := json.Unmarshal(raw, &r); err != nil {
		fail("not a run record: " + err.Error())
	}
	ok := true
	say := func(good bool, what string) {
		if !good {
			ok = false
		}
		if !*quiet {
			mark := "ok  "
			if !good {
				mark = "FAIL"
			}
			fmt.Printf("%s %s\n", mark, what)
		}
	}
	payload, err := base64.StdEncoding.DecodeString(r.Payload)
	if err != nil {
		payload, err = base64.URLEncoding.WithPadding(base64.NoPadding).DecodeString(strings.TrimRight(r.Payload, "="))
	}
	if err != nil {
		fail("payload is not base64")
	}
	pub, err1 := hex.DecodeString(r.Signature.PublicKey)
	sig, err2 := hex.DecodeString(r.Signature.Value)
	if err1 != nil || err2 != nil || len(pub) != ed25519.PublicKeySize || len(sig) != ed25519.SignatureSize || r.Signature.Alg != "ed25519" {
		fail("signature block is malformed")
	}
	say(ed25519.Verify(ed25519.PublicKey(pub), payload, sig), "ed25519 signature over the payload bytes, key "+r.Signature.PublicKey[:16]+"...")

	var p struct {
		Nonce       string `json:"nonce"`
		NonceSource string `json:"nonce_source"`
		Node        struct {
			ID string `json:"id"`
		} `json:"node"`
		Image   map[string]any `json:"image"`
		TPM     map[string]any `json:"tpm"`
		Receipt map[string]any `json:"receipt"`
	}
	if err := json.Unmarshal(payload, &p); err != nil {
		fail("signed payload is not JSON")
	}
	say(strings.EqualFold(p.Node.ID, r.Signature.PublicKey), "signing key is the node identity (node id "+short(p.Node.ID)+")")
	if *nonce != "" {
		say(strings.EqualFold(p.Nonce, *nonce) && p.NonceSource == "verifier", "fresh: the record carries our nonce "+short(*nonce))
	}
	for _, d := range []struct{ doc, field string }{{"journal_index", "journal"}, {"egress_policy", "egress_policy"}, {"retired_journals", "retired_journals"}} {
		sec, _ := p.Receipt[d.field].(map[string]any)
		want, _ := sec["root"].(string)
		if want == "" {
			want, _ = sec["sha256"].(string)
		}
		doc := r.Docs[d.doc]
		if doc == nil || want == "" {
			say(false, d.field+": absent from the record")
			continue
		}
		got := sha256.Sum256([]byte(*doc))
		say(hex.EncodeToString(got[:]) == want, d.field+" document matches its signed digest "+short(want))
	}
	if *agents != "" && r.Docs["journal_index"] != nil {
		heads := map[string]string{}
		for _, l := range strings.Split(*r.Docs["journal_index"], "\n") {
			f := strings.Fields(l)
			if len(f) == 3 {
				heads[f[0]] = f[1] + " records, chain head " + short(f[2])
			}
		}
		for _, a := range strings.Split(*agents, ",") {
			h, found := heads[a]
			if !found {
				h = "no journal in the signed index"
			}
			say(found, "journal of "+a+": "+h)
		}
	}
	if !*quiet {
		if v, _ := p.Image["version"].(string); v != "" {
			fmt.Printf("info image %s\n", v)
		}
		if present, _ := p.TPM["present"].(bool); present {
			fmt.Println("info tpm present (check the quote separately)")
		} else {
			fmt.Printf("info no TPM on this machine (%v): signed by the node key, not hardware-quoted\n", p.TPM["reason"])
		}
	}
	if ok {
		fmt.Println("VERIFIED")
		return
	}
	fmt.Println("NOT VERIFIED")
	os.Exit(1)
}

func short(s string) string {
	if len(s) > 16 {
		return s[:16] + "..."
	}
	return s
}

func fail(msg string) {
	fmt.Fprintln(os.Stderr, "verify-record: "+msg)
	fmt.Println("NOT VERIFIED")
	os.Exit(1)
}

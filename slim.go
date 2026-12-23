package main

import (
	"bytes"
	"compress/gzip"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
)

// A slim download is the signed raw disk with its second update slot (B)
// zeroed, gzipped, plus a recipe that says how to rebuild B from A: B starts
// as a copy of A and differs from it in a few bytes (a filesystem serial,
// the verity superblock). That halves the download.
//
// Neither file is signed, and neither needs to be: the rebuilt disk must hash
// to the raw_sha256 in the SIGNED manifest, or it is thrown away. The gzip and
// the JSON are parsed by Go's standard library only, never by QEMU, and every
// size and offset in the recipe is bounded before it is used.

type slimRecipe struct {
	Format   string      `json:"format"`
	RawBytes int64       `json:"raw_bytes"`
	Copy     []slimCopy  `json:"copy"`
	Patch    []slimPatch `json:"patch"`
}

type slimCopy struct {
	From int64 `json:"from"`
	To   int64 `json:"to"`
	Len  int64 `json:"len"`
}

type slimPatch struct {
	At  int64  `json:"at"`
	Hex string `json:"hex"`
}

const (
	slimMaxGz     = 1 << 30
	slimMaxCopies = 16
	slimMaxPatch  = 64 << 10
)

// fetchSlim gets <stem>.slim.json and <stem>.slim.gz with get and rebuilds
// the raw disk. errNotFound when the slim files are not offered.
func fetchSlim(get func(name, out string, max int64, progress bool) error, in, stem string, m *manifest) error {
	base := filepath.Join(in, stem)
	if err := get(stem+".slim.json", base+".slim.json", 65536, false); err != nil {
		return err
	}
	rawBytes, err := strconv.ParseInt(m.F("raw_bytes"), 10, 64)
	if err != nil || rawBytes <= 0 || rawBytes > 64<<30 {
		return refuse("the signed manifest carries no usable raw_bytes.")
	}
	if !reSHA.MatchString(m.F("raw_sha256")) {
		return refuse("the signed manifest carries no sha256 for the raw image.")
	}
	step("downloading %s (slim: one update slot, rebuilt here)", stem+".slim.gz")
	if err := get(stem+".slim.gz", base+".slim.gz", slimMaxGz, true); err != nil {
		if errors.Is(err, errNotFound) {
			return errNotFound
		}
		return fmt.Errorf("the slim download failed: %v", err)
	}
	wait("rebuilding the full disk...")
	out := filepath.Join(in, m.F("raw_name"))
	if err := rebuildSlim(base+".slim.gz", base+".slim.json", out, rawBytes); err != nil {
		os.Remove(out)
		return err
	}
	return nil
}

func rebuildSlim(gzPath, recipePath, out string, rawBytes int64) error {
	rb, err := readCapped(recipePath, 65536)
	if err != nil {
		return err
	}
	var r slimRecipe
	if err := json.Unmarshal(rb, &r); err != nil || r.Format != "volent-slim/1" {
		return refuse("the slim recipe is not readable.")
	}
	if r.RawBytes != rawBytes {
		return refuse(fmt.Sprintf("the slim recipe is for a %d-byte disk; the signed manifest says %d.", r.RawBytes, rawBytes))
	}
	if len(r.Copy) > slimMaxCopies {
		return refuse("the slim recipe has too many copies.")
	}
	inRange := func(off, n int64) bool { return off >= 0 && n >= 0 && n <= rawBytes && off <= rawBytes-n }
	for _, c := range r.Copy {
		if !inRange(c.From, c.Len) || !inRange(c.To, c.Len) {
			return refuse("the slim recipe copies outside the disk.")
		}
	}
	patched := 0
	patches := make([][]byte, len(r.Patch))
	for i, p := range r.Patch {
		b, err := hex.DecodeString(p.Hex)
		if err != nil || !inRange(p.At, int64(len(b))) {
			return refuse("the slim recipe patches outside the disk.")
		}
		patched += len(b)
		if patched > slimMaxPatch {
			return refuse("the slim recipe patches too much.")
		}
		patches[i] = b
	}

	g, err := os.Open(gzPath)
	if err != nil {
		return err
	}
	defer g.Close()
	zr, err := gzip.NewReader(g)
	if err != nil {
		return refuse("the slim download is not gzip.")
	}
	f, err := os.OpenFile(out, os.O_CREATE|os.O_TRUNC|os.O_RDWR, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()
	// Zero blocks are skipped rather than written, so the disk stays sparse
	// where the filesystem allows it.
	n, err := sparseCopy(f, io.LimitReader(zr, rawBytes+1))
	if err != nil {
		return err
	}
	if n != rawBytes {
		return refuse(fmt.Sprintf("the slim download unpacks to %d bytes; the signed manifest says %d.", n, rawBytes))
	}
	if err := f.Truncate(rawBytes); err != nil {
		return err
	}
	buf := make([]byte, 1<<20)
	for _, c := range r.Copy {
		for done := int64(0); done < c.Len; {
			k := min(int64(len(buf)), c.Len-done)
			if _, err := f.ReadAt(buf[:k], c.From+done); err != nil {
				return err
			}
			if !allZero(buf[:k]) {
				if _, err := f.WriteAt(buf[:k], c.To+done); err != nil {
					return err
				}
			}
			done += k
		}
	}
	for i, p := range r.Patch {
		if _, err := f.WriteAt(patches[i], p.At); err != nil {
			return err
		}
	}
	return f.Sync()
}

func sparseCopy(f *os.File, r io.Reader) (int64, error) {
	buf := make([]byte, 64<<10)
	var n int64
	for {
		k, err := io.ReadFull(r, buf)
		if k > 0 {
			if allZero(buf[:k]) {
				if _, err := f.Seek(int64(k), io.SeekCurrent); err != nil {
					return n, err
				}
			} else if _, err := f.Write(buf[:k]); err != nil {
				return n, err
			}
			n += int64(k)
		}
		if err == io.EOF || err == io.ErrUnexpectedEOF {
			return n, nil
		}
		if err != nil {
			return n, err
		}
	}
}

func allZero(b []byte) bool {
	for len(b) >= 8 {
		if binary.LittleEndian.Uint64(b) != 0 {
			return false
		}
		b = b[8:]
	}
	for _, c := range b {
		if c != 0 {
			return false
		}
	}
	return true
}

// --- making a slim download (release side) ---------------------------------

// volent _make-slim <disk.raw> <out-base>: zeroes slot B (GPT partitions 3
// and 5, the B halves of boot 2/3 and root 4/5), writes <out-base>.slim.gz
// and the recipe <out-base>.slim.json, then rebuilds from them and checks the
// result is byte-identical to the input.
func cmdMakeSlim(args []string) error {
	if len(args) != 2 {
		return errors.New("usage: volent _make-slim <disk.raw> <out-base>")
	}
	raw, outBase := args[0], args[1]
	f, err := os.Open(raw)
	if err != nil {
		return err
	}
	defer f.Close()
	st, _ := f.Stat()
	parts, err := gptPartitions(f)
	if err != nil {
		return err
	}
	r := slimRecipe{Format: "volent-slim/1", RawBytes: st.Size()}
	zero := map[int64]int64{}
	for _, pair := range [][2]int{{2, 3}, {4, 5}} {
		a, b := parts[pair[0]], parts[pair[1]]
		if a.len == 0 || a.len != b.len {
			return fmt.Errorf("partitions %d and %d are not an A/B pair (%d vs %d bytes)", pair[0], pair[1], a.len, b.len)
		}
		r.Copy = append(r.Copy, slimCopy{From: a.off, To: b.off, Len: a.len})
		zero[b.off] = b.len
		// Patches: every run where B differs from A.
		ab, bb := make([]byte, 1<<20), make([]byte, 1<<20)
		for done := int64(0); done < a.len; {
			k := min(int64(len(ab)), a.len-done)
			f.ReadAt(ab[:k], a.off+done)
			f.ReadAt(bb[:k], b.off+done)
			for i := int64(0); i < k; i++ {
				if ab[i] == bb[i] {
					continue
				}
				j := i
				for j < k && ab[j] != bb[j] {
					j++
				}
				// Merge runs closer than 16 bytes.
				if n := len(r.Patch); n > 0 && b.off+done+i-(r.Patch[n-1].At+int64(len(r.Patch[n-1].Hex)/2)) < 16 {
					last := &r.Patch[n-1]
					start := last.At
					end := b.off + done + j
					seg := make([]byte, end-start)
					f.ReadAt(seg, start)
					last.Hex = hex.EncodeToString(seg)
				} else {
					r.Patch = append(r.Patch, slimPatch{At: b.off + done + i, Hex: hex.EncodeToString(bb[i:j])})
				}
				i = j
			}
			done += k
		}
	}
	// The slim disk: the input with slot B zeroed, gzipped.
	gzf, err := os.Create(outBase + ".slim.gz")
	if err != nil {
		return err
	}
	zw, _ := gzip.NewWriterLevel(gzf, gzip.BestCompression)
	buf := make([]byte, 1<<20)
	zeros := make([]byte, 1<<20)
	for off := int64(0); off < st.Size(); {
		k := min(int64(len(buf)), st.Size()-off)
		f.ReadAt(buf[:k], off)
		for zo, zl := range zero {
			lo, hi := max(off, zo), min(off+k, zo+zl)
			if lo < hi {
				copy(buf[lo-off:hi-off], zeros)
			}
		}
		zw.Write(buf[:k])
		off += k
	}
	zw.Close()
	gzf.Close()
	js, _ := json.MarshalIndent(r, "", "  ")
	if err := os.WriteFile(outBase+".slim.json", append(js, '\n'), 0o644); err != nil {
		return err
	}
	// Prove it: rebuild and compare.
	tmp := outBase + ".check.raw"
	defer os.Remove(tmp)
	if err := rebuildSlim(outBase+".slim.gz", outBase+".slim.json", tmp, st.Size()); err != nil {
		return err
	}
	a, _ := sha256File(raw)
	b, _ := sha256File(tmp)
	if a != b {
		return fmt.Errorf("the rebuilt disk differs from the input (%s vs %s)", b, a)
	}
	gst, _ := os.Stat(outBase + ".slim.gz")
	ok("slim %s.slim.gz: %.1f MB, %d copies, %d patches; rebuilds to sha256 %s", filepath.Base(outBase), float64(gst.Size())/1e6, len(r.Copy), len(r.Patch), a[:12])
	return nil
}

type part struct{ off, len int64 }

func gptPartitions(f *os.File) (map[int]part, error) {
	hdr := make([]byte, 92)
	if _, err := f.ReadAt(hdr, 512); err != nil || !bytes.Equal(hdr[:8], []byte("EFI PART")) {
		return nil, errors.New("no GPT header at LBA 1")
	}
	entLBA := int64(binary.LittleEndian.Uint64(hdr[72:]))
	count := int(binary.LittleEndian.Uint32(hdr[80:]))
	size := int64(binary.LittleEndian.Uint32(hdr[84:]))
	if count > 256 || size < 128 || size > 1024 {
		return nil, errors.New("unusual GPT entry table")
	}
	out := map[int]part{}
	e := make([]byte, size)
	for i := 0; i < count; i++ {
		f.ReadAt(e, entLBA*512+int64(i)*size)
		first := int64(binary.LittleEndian.Uint64(e[32:]))
		last := int64(binary.LittleEndian.Uint64(e[40:]))
		if first == 0 {
			continue
		}
		out[i+1] = part{off: first * 512, len: (last - first + 1) * 512}
	}
	return out, nil
}

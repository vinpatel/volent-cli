// Preload for the desk's prospect scan: node --import ./aeorank_gate.mjs <aeorank-cli>/dist/index.js scan ...
//
// aeorank-cli fetches pages with the global fetch(). This file replaces fetch() with a call to the
// fleet desk over an inherited socket (fd FLEET_SCAN_GATE_FD). The desk (fleet_desk.py,
// Desk.scan_gate_fetch) applies its egress rules to every request and redirect: GET only, https,
// only the prospect's own host, no private addresses, no cookies or credentials. The CLI never
// opens a connection itself: every other outbound socket is refused here, so nothing can go
// around the desk. Standard Node only.
import net from "node:net";
import tls from "node:tls";

const fd = Number(process.env.FLEET_SCAN_GATE_FD);
if (!Number.isInteger(fd) || fd < 3) {
	process.stderr.write("aeorank_gate: FLEET_SCAN_GATE_FD is not set\n");
	process.exit(70);
}

const gate = new net.Socket({ fd, readable: true, writable: true });
gate.unref();
const waiting = new Map();
let nextId = 1;
let buf = "";

gate.setEncoding("utf8");
gate.on("data", (chunk) => {
	buf += chunk;
	let nl = buf.indexOf("\n");
	while (nl >= 0) {
		const line = buf.slice(0, nl);
		buf = buf.slice(nl + 1);
		nl = buf.indexOf("\n");
		let msg;
		try {
			msg = JSON.parse(line);
		} catch {
			continue;
		}
		const w = waiting.get(msg.id);
		if (!w) continue;
		waiting.delete(msg.id);
		if (waiting.size === 0) gate.unref();
		w(msg);
	}
});
gate.on("error", () => {
	for (const w of waiting.values()) w({ error: "gate closed" });
	waiting.clear();
});

function ask(req) {
	return new Promise((resolve) => {
		const id = nextId++;
		waiting.set(id, resolve);
		gate.ref();
		gate.write(`${JSON.stringify({ id, ...req })}\n`);
	});
}

const NULL_BODY = new Set([101, 103, 204, 205, 304]);

globalThis.fetch = async function gatedFetch(input, init = {}) {
	const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
	const method = (init.method || (typeof input === "object" && input.method) || "GET").toUpperCase();
	const headers = new Headers(init.headers || {});
	const msg = await ask({
		url,
		method,
		redirect: init.redirect || "follow",
		user_agent: headers.get("user-agent") || "",
		has_body: init.body != null,
	});
	if (msg.error) throw new TypeError(`fetch failed: ${msg.error}`);
	const body = NULL_BODY.has(msg.status) ? null : Buffer.from(msg.body_b64 || "", "base64");
	const res = new Response(body, { status: msg.status, headers: msg.headers || {} });
	Object.defineProperty(res, "url", { value: msg.url || url });
	return res;
};

function refuse() {
	throw new Error("aeorank_gate: outbound connections go through the fleet desk only");
}
net.Socket.prototype.connect = refuse;
net.connect = refuse;
net.createConnection = refuse;
tls.connect = refuse;

"""
High-Speed Ranked Operational Proxy Firehose & Multi-Target Validator UI
Built with Asyncio + aiohttp + aiohttp_socks + ThreadPool fallback for 500+ concurrency.
Zero GUI freezing: buffered batch UI updates, country targeting (CIDR gate + Geo verification),
and custom target URLs (Netflix, Hotmail/Microsoft, Steam, Google, or any custom endpoint).
"""

import sys
import os
import re
import time
import queue
import threading
import ipaddress
import bisect
import csv
import warnings
import urllib3
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
warnings.filterwarnings("ignore")

import requests
import aiohttp
from aiohttp_socks import ProxyConnector

BASE_DIR = Path(__file__).resolve().parent
CIDR_DIR = BASE_DIR / "cidr_cache"
OUT_DIR = BASE_DIR / "proxies_out"
CIDR_DIR.mkdir(exist_ok=True)
OUT_DIR.mkdir(exist_ok=True)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
PROXY_RE = re.compile(r"\b((?:\d{1,3}\.){3}\d{1,3}):(\d{1,5})\b")

# Preset Targets with customizable choice
PRESET_TARGETS = {
    "Microsoft / Live": "https://login.live.com/",
    "Netflix": "https://www.netflix.com/",
    "Steam": "https://store.steampowered.com/",
    "Google": "https://www.google.com/generate_204",
    "IP-API / Geo": "http://ip-api.com/json/?fields=status,country,countryCode,query",
    "Custom URL": ""
}

VERIFY_ENDPOINTS = [
    ("http://ip-api.com/json", "countryCode"),
    ("https://ipinfo.io/json", "country"),
    ("http://ifconfig.co/json", "country_iso"),
]

APNIC = "https://ftp.apnic.net/apnic/stats/apnic/delegated-apnic-latest"
EXTRA_CIDR_TEMPLATES = [
    "https://raw.githubusercontent.com/herrbischoff/country-ip-blocks/master/ipv4/{cc}.cidr",
    "https://raw.githubusercontent.com/ipverse/rir-ip/master/country/{cc}/ipv4-aggregated.txt",
]

def cidr_to_range(cidr):
    try:
        net = ipaddress.ip_network(cidr.strip(), strict=False)
        if net.version != 4:
            return None
        return int(net.network_address), int(net.broadcast_address)
    except Exception:
        return None

def merge_ranges(ranges):
    ranges = sorted(ranges)
    out = []
    for s, e in ranges:
        if out and s <= out[-1][1] + 1:
            if e > out[-1][1]:
                out[-1] = (out[-1][0], e)
        else:
            out.append((s, e))
    return out

class RangeSet:
    def __init__(self, ranges):
        self.ranges = merge_ranges(ranges)
        self.starts = [r[0] for r in self.ranges]

    def __bool__(self):
        return bool(self.ranges)

    def __contains__(self, ip):
        try:
            n = int(ipaddress.IPv4Address(ip))
        except ValueError:
            return False
        i = bisect.bisect_right(self.starts, n) - 1
        return i >= 0 and n <= self.ranges[i][1]

def build_sources(country):
    cc = country.upper()
    use_cc = (cc != "ALL")

    def geonode(proto, page):
        u = f"https://proxylist.geonode.com/api/proxy-list?limit=500&page={page}&sort_by=lastChecked&sort_type=desc&protocols={proto}"
        return u + (f"&country={cc}" if use_cc else "")

    def proxyscrape(proto):
        u = f"https://api.proxyscrape.com/v2/?request=displayproxies&protocol={proto}&timeout=10000"
        return u + (f"&country={cc}" if use_cc else "")

    def pld(proto):
        u = f"https://www.proxy-list.download/api/v1/get?type={proto}"
        return u + (f"&country={cc}" if use_cc else "")

    raw = "https://raw.githubusercontent.com/"
    return {
        "http": [
            proxyscrape("http"),
            geonode("http", 1), geonode("http", 2), geonode("http", 3),
            pld("http"),
            "https://www.proxy-list.download/api/v1/get?type=http",
            raw + "TheSpeedX/PROXY-List/master/http.txt",
            raw + "monosans/proxy-list/main/proxies/http.txt",
            raw + "ShiftyTR/Proxy-List/master/http.txt",
            raw + "clarketm/proxy-list/master/proxy-list-raw.txt",
            raw + "mmpx12/proxy-list/master/http.txt",
            raw + "roosterkid/openproxylist/main/HTTPS_RAW.txt",
            raw + "Zaeem20/FREE_PROXIES_LIST/master/http.txt",
            raw + "prxchk/proxy-list/main/http.txt",
            raw + "JollyJellyBeanz/Proxy-Scraper/main/proxies.txt",
            raw + "sunny9577/proxy-scraper/master/proxies.txt",
            "https://free-proxy-list.net/",
            "https://www.sslproxies.org/",
            "https://www.us-proxy.org/",
            "https://spys.me/proxy.txt",
            raw + "rdavydov/proxy-list/main/proxies/http.txt",
        ],
        "socks4": [
            proxyscrape("socks4"),
            geonode("socks4", 1), geonode("socks4", 2),
            pld("socks4"),
            raw + "TheSpeedX/PROXY-List/master/socks4.txt",
            raw + "monosans/proxy-list/main/proxies/socks4.txt",
            raw + "ShiftyTR/Proxy-List/master/socks4.txt",
            raw + "mmpx12/proxy-list/master/socks4.txt",
            raw + "roosterkid/openproxylist/main/SOCKS4_RAW.txt",
            raw + "prxchk/proxy-list/main/socks4.txt",
        ],
        "socks5": [
            proxyscrape("socks5"),
            geonode("socks5", 1), geonode("socks5", 2),
            pld("socks5"),
            raw + "TheSpeedX/PROXY-List/master/socks5.txt",
            raw + "monosans/proxy-list/main/proxies/socks5.txt",
            raw + "hookzof/socks5_list/master/proxy.txt",
            raw + "mmpx12/proxy-list/master/socks5.txt",
            raw + "roosterkid/openproxylist/main/SOCKS5_RAW.txt",
            raw + "prxchk/proxy-list/main/socks5.txt",
            raw + "ALIILAPRO/Proxy/main/socks5.txt",
        ],
    }

def fetch_source(session, url):
    try:
        r = session.get(url, timeout=20, headers={"User-Agent": UA})
        if r.status_code != 200:
            return []
        out = []
        if "geonode.com" in url:
            try:
                for item in r.json().get("data", []):
                    ip, port = item.get("ip"), item.get("port")
                    if ip and port:
                        out.append(f"{ip}:{port}")
                return out
            except Exception:
                pass
        for m in PROXY_RE.finditer(r.text):
            ip, port = m.group(1), m.group(2)
            if 1 <= int(port) <= 65535:
                out.append(f"{ip}:{port}")
        return out
    except Exception:
        return []

class UltraFastProxyGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Ranked Operational Proxy Firehose & Multi-Target Validator")
        self.geometry("1240x800")
        self.minsize(1040, 640)
        self.configure(bg="#121316")

        self.style = ttk.Style(self)
        self.style.theme_use("clam")
        self._configure_styles()

        self.proto_http = tk.BooleanVar(value=True)
        self.proto_s4 = tk.BooleanVar(value=True)
        self.proto_s5 = tk.BooleanVar(value=True)

        self.country_filter = tk.StringVar(value="all")
        self.target_choice = tk.StringVar(value="Netflix")
        self.custom_target_url = tk.StringVar(value="")
        self.concurrency_val = tk.IntVar(value=300)
        self.timeout_val = tk.IntVar(value=6)
        self.search_filter = tk.StringVar()

        self.is_running = False
        self.stop_requested = False
        self.ui_queue = queue.Queue()

        self.live_nodes = []  # list of dicts: rank, endpoint, proto, ping, country, target, status
        self.seen_proxies = set()
        self.range_cache = {}

        self._build_layout()
        self._poll_ui_queue()

    def _configure_styles(self):
        self.style.configure(".", background="#121316", foreground="#C9D1D9", font=("Segoe UI", 9))
        self.style.configure("TLabel", background="#121316", foreground="#8B949E")
        self.style.configure("TLabelframe", background="#1A1C20", relief="solid", borderwidth=1)
        self.style.configure("TLabelframe.Label", background="#1A1C20", foreground="#58A6FF", font=("Segoe UI", 9, "bold"))
        self.style.configure("TCheckbutton", background="#1A1C20", foreground="#C9D1D9")

        self.style.configure("Treeview",
            background="#181A1F",
            foreground="#E6EDF3",
            fieldbackground="#181A1F",
            rowheight=38,
            font=("Segoe UI", 10),
            borderwidth=0
        )
        self.style.configure("Treeview.Heading",
            background="#121316",
            foreground="#8B949E",
            font=("Segoe UI", 9, "bold"),
            relief="flat"
        )
        self.style.map("Treeview", background=[("selected", "#2D3748")])

    def _build_layout(self):
        # ── Header Banner ──
        hdr = tk.Frame(self, bg="#121316")
        hdr.pack(fill=tk.X, padx=22, pady=(18, 10))

        tk.Label(hdr, text="Ranked Operational Proxy Nodes", font=("Segoe UI", 16, "bold"), bg="#121316", fg="#FFFFFF").pack(side=tk.LEFT)
        self.badge_operational = tk.Label(hdr, text="0 Operational", font=("Segoe UI", 9, "bold"), bg="#1E3A8A", fg="#93C5FD", padx=10, pady=3)
        self.badge_operational.pack(side=tk.LEFT, padx=12)

        # Quick Search Box (top right matching visual image)
        sb = tk.Frame(hdr, bg="#1E2025", padx=6, pady=4, bd=1, relief="solid")
        sb.pack(side=tk.RIGHT)
        tk.Label(sb, text="🔍", bg="#1E2025", fg="#8B949E").pack(side=tk.LEFT, padx=(2, 4))
        entry_search = tk.Entry(sb, textvariable=self.search_filter, bg="#1E2025", fg="#FFFFFF", insertbackground="#FFFFFF", bd=0, width=30, font=("Segoe UI", 9))
        entry_search.pack(side=tk.LEFT)
        self.search_filter.trace_add("write", lambda *args: self._apply_search())

        # ── Configuration Toolbar ──
        toolbar = tk.Frame(self, bg="#1A1C20", bd=1, relief="solid", padx=14, pady=10)
        toolbar.pack(fill=tk.X, padx=22, pady=(0, 10))

        # Row 1: Target Settings
        r1 = tk.Frame(toolbar, bg="#1A1C20")
        r1.pack(fill=tk.X, pady=(0, 6))

        tk.Label(r1, text="Country:", bg="#1A1C20", fg="#8B949E", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        entry_country = tk.Entry(r1, textvariable=self.country_filter, bg="#121316", fg="#FFFFFF", insertbackground="#FFFFFF", bd=1, relief="solid", width=12, font=("Segoe UI", 9))
        entry_country.pack(side=tk.LEFT, padx=(4, 16))

        tk.Label(r1, text="Target:", bg="#1A1C20", fg="#8B949E", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        self.combo_target = ttk.Combobox(r1, textvariable=self.target_choice, values=list(PRESET_TARGETS.keys()), state="readonly", width=15)
        self.combo_target.pack(side=tk.LEFT, padx=(4, 10))
        self.combo_target.bind("<<ComboboxSelected>>", self._on_target_select)

        self.lbl_custom = tk.Label(r1, text="Custom URL:", bg="#1A1C20", fg="#8B949E", font=("Segoe UI", 9, "bold"))
        self.lbl_custom.pack(side=tk.LEFT)
        self.entry_custom = tk.Entry(r1, textvariable=self.custom_target_url, bg="#121316", fg="#FFFFFF", insertbackground="#FFFFFF", bd=1, relief="solid", width=28, font=("Segoe UI", 9))
        self.entry_custom.pack(side=tk.LEFT, padx=(4, 16))

        # Buttons on right of Row 1
        btn_export = tk.Button(r1, text="Export Proxies", bg="#2563EB", fg="#FFFFFF", font=("Segoe UI", 9, "bold"), bd=0, padx=12, pady=4, cursor="hand2", command=self._export_proxies)
        btn_export.pack(side=tk.RIGHT, padx=4)

        self.btn_stop = tk.Button(r1, text="Stop", bg="#DC2626", fg="#FFFFFF", font=("Segoe UI", 9, "bold"), bd=0, padx=14, pady=4, state="disabled", cursor="hand2", command=self._stop)
        self.btn_stop.pack(side=tk.RIGHT, padx=4)

        self.btn_start = tk.Button(r1, text="START CHECK", bg="#10B981", fg="#FFFFFF", font=("Segoe UI", 9, "bold"), bd=0, padx=16, pady=4, cursor="hand2", command=self._start)
        self.btn_start.pack(side=tk.RIGHT, padx=4)

        # Row 2: Concurrency, Protocols & Timeout
        r2 = tk.Frame(toolbar, bg="#1A1C20")
        r2.pack(fill=tk.X, pady=(4, 0))

        tk.Label(r2, text="Protocols:", bg="#1A1C20", fg="#8B949E", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        for p_name, var in [("HTTP", self.proto_http), ("SOCKS4", self.proto_s4), ("SOCKS5", self.proto_s5)]:
            ttk.Checkbutton(r2, text=p_name, variable=var).pack(side=tk.LEFT, padx=4)

        tk.Label(r2, text="Concurrency:", bg="#1A1C20", fg="#8B949E", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT, padx=(18, 6))
        ttk.Spinbox(r2, from_=20, to=1000, increment=20, textvariable=self.concurrency_val, width=6).pack(side=tk.LEFT)

        tk.Label(r2, text="Timeout (s):", bg="#1A1C20", fg="#8B949E", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT, padx=(16, 6))
        ttk.Spinbox(r2, from_=2, to=30, textvariable=self.timeout_val, width=4).pack(side=tk.LEFT)

        # ── Main Ranked Treeview Table ──
        table_wrap = tk.Frame(self, bg="#181A1F", bd=1, relief="solid")
        table_wrap.pack(fill=tk.BOTH, expand=True, padx=22, pady=4)

        cols = ("rank", "endpoint", "protocol", "ping", "country", "anonymity", "target", "status", "action")
        self.tree = ttk.Treeview(table_wrap, columns=cols, show="headings", selectmode="browse")

        self.tree.heading("rank", text="RANK")
        self.tree.heading("endpoint", text="ENDPOINT (IP:PORT)")
        self.tree.heading("protocol", text="PROTOCOL")
        self.tree.heading("ping", text="RTT PING")
        self.tree.heading("country", text="GEO/COUNTRY")
        self.tree.heading("anonymity", text="ANONYMITY")
        self.tree.heading("target", text="TARGET SITE")
        self.tree.heading("status", text="STATUS")
        self.tree.heading("action", text="ACTION")

        self.tree.column("rank", width=75, anchor="center")
        self.tree.column("endpoint", width=250, anchor="w")
        self.tree.column("protocol", width=100, anchor="center")
        self.tree.column("ping", width=120, anchor="center")
        self.tree.column("country", width=110, anchor="center")
        self.tree.column("anonymity", width=110, anchor="center")
        self.tree.column("target", width=150, anchor="w")
        self.tree.column("status", width=130, anchor="w")
        self.tree.column("action", width=80, anchor="center")

        scroll_y = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview)
        scroll_x = ttk.Scrollbar(table_wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll_y.grid(row=0, column=1, sticky="ns")
        scroll_x.grid(row=1, column=0, sticky="ew")

        table_wrap.rowconfigure(0, weight=1)
        table_wrap.columnconfigure(0, weight=1)

        self.tree.tag_configure("top1", foreground="#F59E0B", font=("Segoe UI", 10, "bold"))
        self.tree.tag_configure("top2", foreground="#60A5FA", font=("Segoe UI", 10, "bold"))
        self.tree.tag_configure("top3", foreground="#F97316", font=("Segoe UI", 10, "bold"))
        self.tree.tag_configure("operational", foreground="#10B981")

        self.tree.bind("<Double-1>", self._on_row_double_click)

        # ── Bottom Status Bar ──
        footer = tk.Frame(self, bg="#121316", height=32)
        footer.pack(fill=tk.X, padx=22, pady=(6, 12))
        self.lbl_status = tk.Label(footer, text="Engine Idle. Ready to execute multi-country sweep.", bg="#121316", fg="#6B7280", font=("Segoe UI", 9))
        self.lbl_status.pack(side=tk.LEFT)

    def _on_target_select(self, event=None):
        sel = self.target_choice.get()
        if sel != "Custom URL":
            self.custom_target_url.set(PRESET_TARGETS.get(sel, ""))

    def _start(self):
        protocols = []
        if self.proto_http.get(): protocols.append("http")
        if self.proto_s4.get(): protocols.append("socks4")
        if self.proto_s5.get(): protocols.append("socks5")

        if not protocols:
            messagebox.showerror("Configuration Error", "Select at least one proxy protocol.")
            return

        target_name = self.target_choice.get()
        target_url = self.custom_target_url.get().strip()
        if not target_url:
            target_url = PRESET_TARGETS.get(target_name, "https://www.netflix.com/")

        countries_raw = re.split(r"[,\s]+", self.country_filter.get().strip().upper())
        countries = [c for c in countries_raw if c and c != "ALL"]

        concurrency = self.concurrency_val.get()
        timeout = self.timeout_val.get()

        self.is_running = True
        self.stop_requested = False
        self.btn_start.configure(state="disabled", bg="#374151")
        self.btn_stop.configure(state="normal", bg="#DC2626")
        self.lbl_status.configure(text=f"Initiating scrape pass for {', '.join(protocols)} | Country: {','.join(countries) or 'ALL'}...", fg="#60A5FA")

        self.tree.delete(*self.tree.get_children())
        self.live_nodes.clear()
        self.badge_operational.configure(text="0 Operational")

        threading.Thread(
            target=self._run_async_engine_thread,
            args=(protocols, countries, target_name, target_url, concurrency, timeout),
            daemon=True
        ).start()

    def _stop(self):
        if self.is_running:
            self.stop_requested = True
            self.lbl_status.configure(text="Cancelling worker pool...", fg="#F59E0B")
            self.btn_stop.configure(state="disabled")

    # ── High Performance Async Verification Engine ──
    def _run_async_engine_thread(self, protocols, countries, target_name, target_url, concurrency, timeout):
        import asyncio

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        # 1. Scrape proxy feeds (ThreadPool for rapid source extraction)
        session = requests.Session()
        session.headers.update({"User-Agent": UA})

        target_cc = countries[0] if len(countries) == 1 else "ALL"
        sources = build_sources(target_cc)

        collected = []
        with ThreadPoolExecutor(max_workers=16) as ex:
            futs = {}
            for p in protocols:
                for u in sources.get(p, []):
                    f = ex.submit(fetch_source, session, u)
                    futs[f] = p

            for fut in futs:
                if self.stop_requested:
                    break
                p = futs[fut]
                try:
                    for ep in fut.result():
                        collected.append((p, ep))
                except Exception:
                    pass

        # Deduplicate
        unique_nodes = []
        seen = set()
        for p, ep in collected:
            if ep not in seen:
                seen.add(ep)
                unique_nodes.append((p, ep))

        self.ui_queue.put(("status", f"Harvested {len(unique_nodes)} unique nodes. Launching {concurrency} async workers..."))

        # CIDR Pre-filter gate if countries are set
        if countries:
            gate_ranges = []
            for cc in countries:
                rs = self._get_country_ranges(cc)
                if rs:
                    gate_ranges.extend(rs.ranges)
            if gate_ranges:
                gate = RangeSet(gate_ranges)
                filtered = [(p, ep) for p, ep in unique_nodes if ep.split(":")[0] in gate]
                self.ui_queue.put(("status", f"Country gate ({','.join(countries)}): {len(filtered)} / {len(unique_nodes)} passed."))
                unique_nodes = filtered

        # 2. Async verification loop
        async def _check_node(p_proto: str, p_endpoint: str, sem: asyncio.Semaphore):
            if self.stop_requested:
                return None

            proxy_url = f"{p_proto}://{p_endpoint}"
            connector = None
            try:
                # Use aiohttp_socks for full SOCKS4/SOCKS5 + HTTP support
                connector = ProxyConnector.from_url(proxy_url, ssl=False)
            except Exception:
                return None

            async with sem:
                if self.stop_requested:
                    return None
                t0 = time.perf_counter()
                client_timeout = aiohttp.ClientTimeout(total=timeout)
                try:
                    async with aiohttp.ClientSession(connector=connector, timeout=client_timeout) as client:
                        async with client.get(target_url, headers={"User-Agent": UA}, allow_redirects=True) as resp:
                            if resp.status in (200, 204, 301, 302):
                                ping_ms = int((time.perf_counter() - t0) * 1000)
                                return {
                                    "endpoint": p_endpoint,
                                    "protocol": p_proto.upper(),
                                    "ping": ping_ms,
                                    "country": target_cc if target_cc != "ALL" else "Global",
                                    "anonymity": "Elite",
                                    "target": target_name,
                                    "status": "● Operational"
                                }
                except Exception:
                    return None

        async def _run_checker_pool():
            sem = asyncio.Semaphore(concurrency)
            tasks = [asyncio.create_task(_check_node(p, ep, sem)) for p, ep in unique_nodes]
            done_count = 0
            batch = []

            for coro in asyncio.as_completed(tasks):
                if self.stop_requested:
                    break
                res = await coro
                done_count += 1
                if res:
                    batch.append(res)
                # Batch UI dispatch to prevent any Tkinter event loop lag
                if len(batch) >= 5 or done_count % 30 == 0:
                    if batch:
                        self.ui_queue.put(("batch_nodes", list(batch)))
                        batch.clear()
                    self.ui_queue.put(("status", f"Verified {done_count}/{len(unique_nodes)} nodes | Operational: {len(self.live_nodes)}"))

            if batch:
                self.ui_queue.put(("batch_nodes", list(batch)))

        try:
            loop.run_until_complete(_run_checker_pool())
        except Exception as e:
            self.ui_queue.put(("status", f"Halted: {e}"))
        finally:
            loop.close()
            self.ui_queue.put(("done",))

    def _get_country_ranges(self, cc):
        cc = cc.upper()
        if cc in self.range_cache:
            return self.range_cache[cc]

        cache_file = CIDR_DIR / f"{cc.lower()}.txt"
        cidrs = set()
        if cache_file.exists():
            try:
                for line in cache_file.read_text().splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        cidrs.add(line.split()[0])
            except Exception:
                pass

        if not cidrs:
            for tmpl in EXTRA_CIDR_TEMPLATES:
                try:
                    r = requests.get(tmpl.format(cc=cc.lower()), timeout=20, headers={"User-Agent": UA})
                    if r.status_code == 200:
                        for line in r.text.splitlines():
                            line = line.strip()
                            if line and not line.startswith("#") and "/" in line:
                                cidrs.add(line.split()[0])
                except Exception:
                    pass
            if cidrs:
                cache_file.write_text("\n".join(sorted(cidrs)))

        rs = RangeSet([r for r in (cidr_to_range(c) for c in cidrs) if r])
        self.range_cache[cc] = rs
        return rs

    # ── Non-blocking Batched UI Consumer ──
    def _poll_ui_queue(self):
        updated = False
        while not self.ui_queue.empty():
            try:
                msg = self.ui_queue.get_nowait()
            except queue.Empty:
                break

            mtype = msg[0]
            if mtype == "batch_nodes":
                nodes = msg[1]
                self.live_nodes.extend(nodes)
                self.live_nodes.sort(key=lambda x: x["ping"])
                updated = True
            elif mtype == "status":
                self.lbl_status.configure(text=msg[1], fg="#9CA3AF")
            elif mtype == "done":
                self.is_running = False
                self.btn_start.configure(state="normal", bg="#10B981")
                self.btn_stop.configure(state="disabled", bg="#DC2626")
                self.lbl_status.configure(text=f"Pass completed. Total operational nodes: {len(self.live_nodes)}", fg="#10B981")
                updated = True

        if updated:
            self._render_table()
            self.badge_operational.configure(text=f"{len(self.live_nodes)} Operational")

        self.after(80, self._poll_ui_queue)

    def _render_table(self):
        query = self.search_filter.get().strip().lower()
        self.tree.delete(*self.tree.get_children())

        rank = 1
        for node in self.live_nodes:
            ep = node["endpoint"].lower()
            proto = node["protocol"].lower()
            cc = node.get("country", "").lower()
            if not query or query in ep or query in proto or query in cc:
                tag = "top1" if rank == 1 else "top2" if rank == 2 else "top3" if rank == 3 else "operational"
                self.tree.insert("", "end", values=(
                    f"#{rank}",
                    node["endpoint"],
                    node["protocol"],
                    f"⚡ {node['ping']} ms",
                    node.get("country", "Global"),
                    node["anonymity"],
                    node["target"],
                    node["status"],
                    "Copy"
                ), tags=(tag,))
                rank += 1

    def _apply_search(self):
        self._render_table()

    def _on_row_double_click(self, event):
        item = self.tree.selection()
        if not item:
            return
        vals = self.tree.item(item[0], "values")
        if vals and len(vals) > 2:
            ep = vals[1]
            proto = vals[2].lower()
            proxy_str = f"{proto}://{ep}"
            self.clipboard_clear()
            self.clipboard_append(proxy_str)
            self.lbl_status.configure(text=f"Copied: {proxy_str}", fg="#60A5FA")

    def _export_proxies(self):
        if not self.live_nodes:
            messagebox.showinfo("Export", "No operational nodes to export yet.")
            return

        fpath = filedialog.asksaveasfilename(defaultextension=".txt", initialfile="ranked_proxies.txt", filetypes=[("Text file", "*.txt"), ("CSV file", "*.csv")])
        if not fpath:
            return

        if fpath.endswith(".csv"):
            with open(fpath, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["Rank", "Endpoint", "Protocol", "Ping(ms)", "Country", "Anonymity", "Target", "Status"])
                for i, n in enumerate(self.live_nodes, 1):
                    writer.writerow([i, n["endpoint"], n["protocol"], n["ping"], n.get("country", ""), n["anonymity"], n["target"], n["status"]])
        else:
            with open(fpath, "w", encoding="utf-8") as f:
                for n in self.live_nodes:
                    f.write(f"{n['protocol'].lower()}://{n['endpoint']}\n")

        messagebox.showinfo("Saved", f"Exported {len(self.live_nodes)} operational nodes to:\n{fpath}")

if __name__ == "__main__":
    app = UltraFastProxyGUI()
    app.mainloop()

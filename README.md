# PNETLab MCP Server

MCP server untuk mengendalikan PNETLab melalui session API PNETLab. Server ini
menyediakan interface yang dapat dipanggil MCP client untuk mengelola lab,
node, link, konfigurasi, lifecycle, console, command execution, dan evidence
jaringan.

Proyek ini adalah fork dari
[`axiom-works-ai/eveng-mcp-server`](https://github.com/axiom-works-ai/eveng-mcp-server)
dengan adapter khusus PNETLab. MCP menjalankan tindakan dan mengembalikan hasil
mentah; interpretasi semantic atau PASS/FAIL dilakukan oleh sistem pemanggil.

## Fitur

- Login dan session binding otomatis ke lab PNETLab.
- Inventory lab, node, interface, link, image, status, dan versi runtime.
- Pembuatan, clone, start, stop, wipe, reset, backup, dan restore lab/node.
- Pembuatan network bridge dan koneksi interface tanpa menghapus link yang ada.
- Push startup-config dengan hash dan readback untuk verifikasi artifact.
- Pembacaan running-config dan startup-config secara terpisah.
- `execute_command` dengan raw output, status completion, timeout, truncation,
  stderr, exit code bila tersedia, dan log operasi.
- `run_commands` untuk membaca banyak command `show`/`ping`/`traceroute` dari
  beberapa node Cisco/VPCS sekaligus, dengan satu sesi console per node.
- Console interaktif melalui Guacamole untuk bootstrap dan konfigurasi runtime.
- Profil execution berdasarkan override node, image, lalu template.
- Bootstrap Linux melalui console, pinned SSH host key, UUID guest, dan
  rediscovery endpoint setelah reboot.
- Probe ping, TCP, dan traceroute numerik dengan interface/alamat sumber.
- Pengumpulan evidence routing, OSPF, interface, ACL, attachment, dan counters.
- Preflight Linux bounded melalui `ensure_linux_ready`: rediscovery SSH ter-pin,
  pemulihan alamat/gateway NIC eksperimen, dan verifikasi TCP/22.

## Instalasi

Butuh Python 3.11 atau lebih baru. Dengan [uv](https://docs.astral.sh/uv/),
versi dependensi mengikuti `uv.lock`:

```powershell
uv sync --extra dev
.venv\Scripts\python.exe -m pnetlab_mcp_server
```

Tanpa uv:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Server menggunakan MCP melalui stdio. MCP client harus menjalankan interpreter
Python dari virtual environment yang sama.

## Konfigurasi

Salin `.env.example` menjadi `.env` dan isi nilai lokal:

```dotenv
PNETLAB_HOST=http://pnetlab.example
PNETLAB_USERNAME=<akun-pnetlab>
PNETLAB_PASSWORD=<password-pnetlab>
PNETLAB_VERIFY_SSL=false

PNETLAB_DEBIAN10_USERNAME=<username-guest>
PNETLAB_DEBIAN10_PASSWORD=<password-guest>
PNETLAB_MANAGEMENT_CIDR=<management-cidr>
```

Environment variable dari proses memiliki prioritas atas `.env`. Password tidak
ditulis ke result tool atau log evidence. Gunakan akun MCP khusus karena PNETLab
membatasi satu session aktif per akun.

## Integrasi dengan `network-agent-repo-v1`

Gunakan MCP sebagai lapisan transport dan eksekusi saja. Compiler, Jinja2,
semantic evaluator, shared assurance, dan translator tetap berada di repository
riset dan tidak boleh memanggil MCP atau membaca hidden oracle.

Urutan integrasi yang tetap adalah:

1. Repository riset membuat artifact konfigurasi immutable dan inventory eksplisit (`lab_path`, node ID, interface, alamat host, gateway).
2. Client MCP membuka satu sesi stdio untuk satu run dan memeriksa daftar tool sebelum mutasi pertama.
3. Panggil `ensure_linux_ready` untuk setiap host Linux. Panggilan ini boleh melakukan polling readiness, tetapi hanya melakukan start satu kali dan berhenti jika hasil mutasi tidak pasti.
4. Panggil `reset_trial` untuk router dengan hash artifact dan startup readback. Router diproses serial; `timeout_seconds` berlaku per artifact, sehingga deadline client harus mengakomodasi `jumlah artifact × timeout_seconds` ditambah grace transport.
5. Tunggu convergence menggunakan probe deterministik, lalu panggil `execute_command`, `probe_host`, atau `probe_path` sesuai fixed probe plan.
6. Simpan envelope MCP mentah sebelum parsing. Evaluator hanya menerima evidence yang sudah dikumpulkan dan tidak menjalankan command sendiri.

Adapter harus menyimpan `operation_id`, `lab_path`, `node_id`, status, timeout/truncation, raw output, dan langkah preflight. Setiap run memakai output directory baru. Run yang terputus harus diaudit dari receipt terakhir; jangan mengirim ulang reset, konfigurasi, atau probe yang completion-nya tidak diketahui.

Contoh launcher repository riset:

```powershell
$env:PYTHONPATH = '.runner-deps;src'
python scripts/run_golden_mcp.py `
  --mcp-python ..\mcp-server\.venv\Scripts\python.exe `
  --mcp-cwd ..\mcp-server `
  --inventory experiments/live-acceptance-20261009/inventory.live.json `
  --baseline experiments/live-acceptance-20261009/baseline `
  --output experiments/golden-<unique-run-id>
```

Launcher harus memeriksa capability `ensure_linux_ready`, `reset_trial`, `execute_command`, dan `probe_host`, lalu menutup sesi setelah run. Jangan memakai kembali output directory yang sudah ada.

## Memilih tool baca

| Kebutuhan | Tool |
|---|---|
| Beberapa command `show`, atau beberapa router | `run_commands` |
| Satu command apa pun, termasuk Linux | `execute_command` |
| Bundel routing, OSPF, ACL, dan config satu router | `collect_router_evidence` |
| Nama node, status, dan wiring saja | `get_lab` dengan `summary=true` |

```json
{
  "lab_path": "/topo01-mcp-trial.unl",
  "node_ids": [1, 3, 4],
  "commands": ["show ip ospf neighbor", "show run | section router ospf"],
  "timeout_seconds": 60
}
```

`run_commands` menolak command yang dapat mengubah state sebelum membuka
koneksi. Node diproses paralel dan kegagalan satu node tidak menghentikan node
lain. Setiap command meninggalkan file evidence sendiri di `log_path`. Rincian
kontraknya ada di [`docs/text-execution.md`](docs/text-execution.md).

Kegagalan yang diperkirakan, misalnya node tidak ditemukan atau request ditolak
PNETLab, dikembalikan sebagai error MCP dengan pesan aslinya. Kegagalan internal
hanya dicatat di log server.

## Alur umum

1. Ambil inventory dengan `get_lab` atau `environment_snapshot`.
2. Siapkan node dan koneksi interface.
3. Push artifact konfigurasi dan verifikasi readback.
4. Jalankan lifecycle node atau lab.
5. Gunakan `execute_command`, `get_running_config`, atau console untuk inspeksi.
6. Gunakan probe dan pengumpulan evidence sesuai kebutuhan eksperimen.
7. Simpan log mentah dan backup lab untuk reproduksi.

`reset_trial` dan operasi wipe bersifat destruktif terhadap target yang dipilih.
Gunakan lab terisolasi dan simpan backup sebelum mengulang eksperimen.

## Keamanan dan identitas runtime

`execute_command` dapat menjalankan command pada node yang diizinkan akun
PNETLab dan profil execution. Batasi akses ke server MCP, akun PNETLab, dan
file `.env`.

Untuk guest Linux, endpoint SSH diterima hanya jika host key yang dipin dan UUID
guest cocok dengan identitas node PNETLab. Jika NIC manajemen memasang default
route yang dapat mencemari probe, MCP melaporkan kebutuhan tindakan dan tidak
menandai node siap untuk evidence eksperimen.

Node ID, endpoint, dan IP hasil discovery bersifat runtime. Nilai tersebut tidak
digunakan sebagai identitas permanen lintas lab atau recreate node.

### `ensure_linux_ready`

Tool ini dipanggil sebelum deployment atau probe host:

```json
{
  "lab_path": "/topo01-mcp-trial.unl",
  "node_id": 2,
  "cidr": "10.1.0.10/24",
  "gateway": "10.1.0.1",
  "start_if_stopped": true,
  "require_tcp22": true,
  "timeout_seconds": 600
}
```

`status=ready` berarti identitas boot saat ini cocok, alamat dan gateway eksperimen telah diverifikasi, dan TCP/22 aktif jika diminta. Status lain menghentikan run dan harus didiagnosis dari receipt. Alamat eksperimen bersifat volatile setelah reboot, sehingga `status=2` saja tidak cukup. Host tanpa trusted identity memerlukan bootstrap console satu kali.

Polling hanya berlaku untuk readiness read-only. Start node, perubahan alamat, dan aktivasi service tidak diulang otomatis setelah respons timeout atau tidak pasti.

## Struktur dokumentasi

- [`docs/text-execution.md`](docs/text-execution.md): kontrak raw command dan
  status completion.
- [`docs/debian-bootstrap.md`](docs/debian-bootstrap.md): bootstrap Linux dan
  discovery SSH.
- [`docs/LINUX_READINESS_PREFLIGHT.md`](docs/LINUX_READINESS_PREFLIGHT.md): kontrak preflight bounded.
- [`CHANGELOG.md`](CHANGELOG.md): catatan perubahan implementasi dan validasi.

## Pengembangan

```powershell
.\.venv\Scripts\python.exe -m pytest -q -n 4 tests/offline
.\.venv\Scripts\python.exe -m compileall -q src/pnetlab_mcp_server
```

Unit test offline tidak memerlukan PNETLab dan hanya menulis ke folder sementara. Test live memerlukan server,
kredensial, image, dan jaringan yang sesuai.

## Lisensi

Apache-2.0. Proyek ini mempertahankan atribusi fork kepada upstream
`axiom-works-ai/eveng-mcp-server`.


### Console write safety

`send_console`, `read_console(commands)`, Linux bootstrap VNC input, and the IOS initial-dialog helper record metadata-only intent before one console/Telnet attempt. A disconnect or cancellation after intent quarantines further mutations until the operator reconciles remote state; commands are never replayed automatically. The journal deliberately omits console input text and digest because input may contain passwords. A completed send means only local delivery finished, so verify the actual device state separately. `read_console()` without commands captures a screenshot without sending Enter. Router text execution and guest SSH are separate paths; this console journal does not protect them.

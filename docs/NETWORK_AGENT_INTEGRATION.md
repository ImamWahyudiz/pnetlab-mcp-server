# Network Agent integration contract

Dokumen ini adalah kontrak operasional antara `mcp-server` dan `network-agent-repo-v1`. MCP hanya menyediakan transport, lifecycle, command execution, probe, dan evidence. Semantic interpretation dan evaluasi tetap di repository riset.

## Satu run

Gunakan satu MCP stdio session untuk preflight, deployment, convergence, dan collection. Simpan capability list dan source/config manifest sebelum mutasi. Gunakan output directory baru untuk setiap run.

```text
public inventory
  -> ensure_linux_ready (setiap host; readiness dan TCP/22)
  -> reset_trial (router; hash + startup readback)
  -> fixed convergence probes
  -> execute_command / probe_host / probe_path
  -> raw receipts
  -> parser dan evaluator di repository riset
```

`ensure_linux_ready` membutuhkan node Debian yang sudah memiliki trusted SSH identity. Ia dapat menunggu node boot dan mengembalikan alamat eksperimen yang ditentukan caller, tetapi tidak melakukan console enrollment, wipe, atau semantic probe.

## Resume dan failure handling

Setiap request ditulis sebagai attempt sebelum dipanggil dan raw response disimpan sesudahnya. Jika proses mati setelah request dikirim tetapi sebelum completion diketahui, perlakukan operasi sebagai **unknown**. Audit state dan receipt dahulu; jangan mengirim ulang mutasi atau probe. Readiness read-only boleh dipoll selama deadline yang sama. Reset dan trial baru harus memakai directory baru.

MCP mengembalikan `timeout`, `failed`, `requires_action`, atau evidence tidak lengkap secara fail-closed. Caller tidak boleh mengubahnya menjadi PASS dan tidak boleh memperbaiki raw output.


`reset_trial.timeout_seconds` adalah batas per artifact/router. Artifact diproses serial agar lifecycle dan console tidak bertabrakan. Deadline client untuk satu panggilan `reset_trial` karena itu harus sekurang-kurangnya `jumlah_artifact × timeout_seconds + transport_grace`; jangan memakai timeout satu router sebagai deadline seluruh request.

## Batas semantic

MCP tidak menerima hidden oracle, REQ ID, expected verdict, mutation label, atau hasil trial sebelumnya. Compiler/Jinja2 tidak mengimpor client MCP. Shared assurance hanya menerima evidence yang sudah dikumpulkan; independent oracle evaluation berada di repository riset dan berjalan setelah raw evidence tersimpan.


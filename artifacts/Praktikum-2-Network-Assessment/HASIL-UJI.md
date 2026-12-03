# Hasil Uji Praktikum 2 Network Assessment

Lab PNETLab: `/Praktikum-2-Network-Assessment.unl`

## Topologi dan alamat

| Node | Alamat | Peran |
|---|---|---|
| AUDITOR-PC | 192.168.10.10/24 | Nmap, ping, dan iPerf3 client |
| SW-ACCESS | Layer 2 VLAN 1 | Switch akses Cisco IOL |
| R1-GATEWAY | 192.168.10.1/24, 10.10.10.1/24, WAN DHCP | Routing dan PAT Cisco IOL |
| SERVER-TARGET | 192.168.10.20/24 | SSH, HTTP, dan iPerf3 server |
| INTERNAL-HOST | 10.10.10.50/24 | Uji routing antarsegmen |

## Ringkasan hasil nyata

- Pre-flight: gateway, Server-Target, Internal-Host, 8.8.8.8, dan google.com berhasil, masing-masing 0% packet loss.
- ARP discovery: 3 host aktif pada 192.168.10.0/24.
- Port terbuka Server-Target: 22/tcp SSH, 80/tcp HTTP, dan 5201/tcp iPerf3.
- Deteksi OS: Linux kernel 4.x/5.x (fingerprint Nmap bersifat perkiraan karena target berupa container).
- ICMP 100 paket: 0% loss; RTT min/avg/max/mdev 0.235/1.300/7.181/0.915 ms.
- UDP 10 Mbps selama 30 detik: jitter 0.107 ms; loss 6/25.900 datagram atau 0.023%.
- TCP single-stream 30 detik: 1.24 GBytes, 355 Mbps, 14.037 retransmisi.
- TCP 4-stream 30 detik: 1.13 GBytes, 323 Mbps receiver, 27.551 retransmisi sender.

## Evaluasi

Konektivitas LAN, routing antarsegmen, NAT internet, DNS, discovery, dan ketiga layanan target berfungsi. Latensi, packet loss ICMP, jitter, dan loss UDP memenuhi ambang pada lembar kerja. Throughput TCP tidak mencapai contoh 938-948 Mbps dan retransmisi tinggi; hasil ini menunjukkan bottleneck atau ketidakcocokan duplex/emulasi pada jalur Cisco IOL, sehingga baseline aktual harus dicatat sebagai sekitar 323-355 Mbps, bukan mengganti hasil dengan angka contoh modul.

Konfigurasi Cisco telah diekspor dari running-config ke startup-config. Konfigurasi IP Docker tersimpan sebagai startup-config dinamis dan telah dibuktikan melalui siklus wipe/start. Image `praktikum2/server-target:latest` membuat SSH, HTTP, dan iPerf3 otomatis aktif pada setiap boot.

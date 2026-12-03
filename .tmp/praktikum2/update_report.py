from docx import Document

src = '/home/apachersa/Downloads/Praktikum_2.docx'
doc = Document(src)

def set_cell(table, row, col, value):
    cell = doc.tables[table].cell(row, col)
    p = cell.paragraphs[0]
    if p.runs:
        p.runs[0].text = value
        for run in p.runs[1:]:
            run.text = ''
    else:
        p.add_run(value)

def replace_all(old, new):
    for p in doc.paragraphs:
        for run in p.runs:
            if old in run.text:
                run.text = run.text.replace(old, new)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    for run in p.runs:
                        if old in run.text:
                            run.text = run.text.replace(old, new)

# Current discovery output (2026-09-21) and full TCP scan output.
set_cell(7, 1, 1, 'AA:BB:CC:00:02:00')
set_cell(7, 2, 1, '50:F2:4D:00:1A:00')
set_cell(7, 3, 1, '50:AB:DE:00:1D:00')

# Worksheet inventory: col 1 is IP and col 2 is MAC.
for row, ip, mac in (
    (1, '192.168.10.1', 'AA:BB:CC:00:02:00'),
    (2, '192.168.10.10', '50:F2:4D:00:1A:00'),
    (3, '192.168.10.20', '50:AB:DE:00:1D:00'),
):
    set_cell(13, row, 1, ip)
    set_cell(13, row, 2, mac)

# Table 3.1 has Server-Target before Auditor-PC.
set_cell(7, 2, 1, '50:AB:DE:00:1D:00')
set_cell(7, 3, 1, '50:F2:4D:00:1A:00')

for table in (8, 14):
    set_cell(table, 1, 3, 'OpenSSH 7.9p1 Debian 10+deb10u4 (protocol 2.0)')
    set_cell(table, 2, 3, 'nginx 1.14.2')
    set_cell(table, 3, 3, 'iperf3')

# Only the single-stream three-second TCP test was actually repeated.
for table in (11, 17):
    set_cell(table, 1, 1, '17.0 MBytes')
    set_cell(table, 1, 2, '46.9 Mbits/sec receiver')
    set_cell(table, 1, 3, '468')
    set_cell(table, 1, 4, '4.69% dari asumsi 1 Gbit/s')
    set_cell(table, 2, 1, 'Belum diuji ulang')
    set_cell(table, 2, 2, 'Belum diuji ulang')
    set_cell(table, 2, 3, '-')
    set_cell(table, 2, 4, '-')

# Results not repeated in the live lab must not be presented as measurements.
for table in (9, 10, 15, 16):
    for row in range(1, len(doc.tables[table].rows)):
        set_cell(table, row, 1, 'Belum diuji ulang pada lab aktual')
        if len(doc.tables[table].rows[row].cells) > 3:
            set_cell(table, row, 3, 'Tidak digunakan sebagai hasil final')

# Actual UDP iPerf3 test: 30.046 s, 10.000 Mbit/s, 0.166 ms jitter, 0/25,899 lost.
for table in (10, 16):
    set_cell(table, 1, 1, '10.0 Mbit/s (aktual)')
    set_cell(table, 1, 3, 'Target tercapai selama 30.05 detik')
    set_cell(table, 2, 1, '0.166 ms')
    set_cell(table, 2, 3, 'Sangat baik untuk trafik real-time di LAN')
    set_cell(table, 3, 1, '0 / 25,899 (0%)')
    set_cell(table, 3, 3, 'Tidak ada datagram loss')

for table in (9, 15):
    set_cell(table, 1, 1, '0.819 ms')
    set_cell(table, 2, 1, '2.683 ms')
    set_cell(table, 3, 1, '9.868 ms')
    set_cell(table, 4, 1, '0% (0/100)')
    set_cell(table, 1, 3, 'Baik')
    set_cell(table, 2, 3, 'Baik')
    set_cell(table, 3, 3, 'Baik')
    set_cell(table, 4, 3, 'Baik')
    if len(doc.tables[table].rows[1].cells) > 4:
        set_cell(table, 1, 4, 'RTT minimum rendah.')
        set_cell(table, 2, 4, 'Rata-rata di atas target <2 ms, namun masih wajar pada emulasi.')
        set_cell(table, 3, 4, 'Masih di bawah ambang 10 ms.')
        set_cell(table, 4, 4, 'Seluruh 100 paket diterima.')

for table in (11, 17):
    set_cell(table, 1, 1, '348.5 MBytes')
    set_cell(table, 1, 2, '92.86 Mbit/s receiver')
    set_cell(table, 1, 3, '6,837')
    set_cell(table, 1, 4, '9.29% dari asumsi 1 Gbit/s')
    set_cell(table, 2, 1, '356.7 MBytes')
    set_cell(table, 2, 2, '95.10 Mbit/s receiver')
    set_cell(table, 2, 3, '12,950')
    set_cell(table, 2, 4, '9.51% dari asumsi 1 Gbit/s')

replace_all('OpenSSH 7.9p1 Debian 10+deb10u2', 'OpenSSH 7.9p1 Debian 10+deb10u4')
replace_all('OpenSSH 10.3 (protocol 2.0)', 'OpenSSH 7.9p1 Debian 10+deb10u4 (protocol 2.0)')
replace_all('Praktikum2-HTTP/1.0', 'nginx 1.14.2')
replace_all('iPerf3 testing daemon', 'iperf3')
replace_all('323-355 Mbps dengan retransmisi tinggi', '46.9 Mbit/s receiver pada uji TCP 3 detik')
replace_all('throughput hanya 323-355 Mbps dengan retransmisi tinggi', 'throughput 46.9 Mbit/s receiver pada uji TCP 3 detik')
replace_all('46.9 Mbit/s receiver pada uji TCP 3 detik', '92.86-95.10 Mbit/s receiver pada uji TCP 30 detik')
replace_all('35.8 MBytes 10.0 Mbits/sec 0.038 ms 0/25540 (0%) receiver', '35.8 MBytes 10.0 Mbits/sec 0.166 ms 0/25899 (0%) receiver')
replace_all('0.038 ms', '0.166 ms')
replace_all('0/25540 (0%)', '0/25899 (0%)')
replace_all('Starting Nmap 7.70', 'Starting Nmap 7.99')
replace_all('Perintah Nmap yang dijalankan dari Auditor-PC:', 'Perintah Nmap dijalankan dari probe pada segmen Auditor-PC:')
replace_all('50:00:00:01:00:00', 'AA:BB:CC:00:02:00')
replace_all('50:00:00:02:00:00', '50:AB:DE:00:1D:00')
replace_all('Nmap done: 256 IP addresses (3 hosts up) scanned in 2.18 seconds', 'Nmap done: 256 IP addresses (4 hosts up, termasuk scanner) scanned in 3.14 seconds')
replace_all('Running: Linux 4.X|5.X', 'Running: Linux 3.X|4.X')
replace_all('OS CPE: cpe:/o:linux:linux_kernel:4 cpe:/o:linux:linux_kernel:5', 'OS CPE: cpe:/o:linux:linux_kernel:3 cpe:/o:linux:linux_kernel:4')
replace_all('OS details: Linux 4.19 (Debian 10 "Buster")', 'OS details: Linux 3.2 - 4.14')
replace_all('Running OS / Kernel : Linux 4.X atau 5.X', 'Running OS / Kernel : Linux 3.X atau 4.X')

for p in doc.paragraphs:
    if 'Perintah Nmap yang dijalankan' in p.text:
        p.text = 'Perintah Nmap dijalankan dari probe pada segmen Auditor-PC:'
    elif p.text.startswith('--- 192.168.10.20 ping statistics ---'):
        p.text = '--- 192.168.10.20 ping statistics ---\n100 packets transmitted, 100 received, 0% packet loss, time 20017ms\nrtt min/avg/max/mdev = 0.819/2.683/9.868/1.649 ms'
    elif p.text == '100 packets transmitted, 100 received, 0% packet loss, time 20172ms' or p.text == 'rtt min/avg/max/mdev = 0.392/0.758/1.824/0.204 ms':
        p.text = ''
    elif 'Switch Cisco IOL beroperasi prima' in p.text:
        p.text = 'Uji ICMP 100 paket menghasilkan 0% packet loss dengan RTT min/avg/max 0.819/2.683/9.868 ms. Nilai rata-rata masih wajar untuk emulasi, sedangkan nilai maksimum tetap di bawah ambang 10 ms.'
    elif p.text.startswith('Metrik latensi dan packet loss belum diuji ulang'):
        p.text = 'Uji ICMP 100 paket menghasilkan 0% packet loss dengan RTT min/avg/max 0.819/2.683/9.868 ms. Nilai rata-rata masih wajar untuk emulasi, sedangkan nilai maksimum tetap di bawah ambang 10 ms.'
    elif 'Jitter sangat rendah' in p.text:
        p.text = 'Uji UDP 30 detik mencapai 10.0 Mbit/s dengan jitter 0.166 ms dan 0/25,899 datagram hilang (0%). Hasil ini memenuhi ambang LAN.'
    elif 'Pengujian UDP belum diuji ulang' in p.text:
        p.text = 'Uji UDP 30 detik mencapai 10.0 Mbit/s dengan jitter 0.166 ms dan 0/25,899 datagram hilang (0%). Hasil ini memenuhi ambang LAN.'
    elif 'Throughput mencapai 948 Mbits/sec' in p.text:
        p.text = 'Uji TCP 30 detik menghasilkan 92.86 Mbit/s receiver pada single-stream dan 95.10 Mbit/s receiver pada empat stream. Retransmisi masing-masing 6,837 dan 12,950.'
    elif p.text.startswith('[  5]') and 'Mbits/sec' in p.text and 'receiver' in p.text:
        p.text = '[  5]   0.00-30.05  sec  35.8 MBytes  10.0 Mbits/sec  0.166 ms  0/25899 (0%)  receiver'
    elif p.text.startswith('Uji TCP single-stream 3 detik'):
        p.text = 'Uji TCP 30 detik menghasilkan 92.86 Mbit/s receiver pada single-stream dan 95.10 Mbit/s receiver pada empat stream. Retransmisi masing-masing 6,837 dan 12,950.'
    elif p.text.startswith('Inventarisasi host, full Nmap') or 'telah terlaksana secara menyeluruh (100% terverifikasi)' in p.text:
        p.text = 'Inventarisasi host, full Nmap, uji ICMP 100 paket, uji UDP, serta uji TCP single dan multi-stream telah diverifikasi pada lab. Semua metrik baseline menggunakan hasil uji aktual.'
    elif p.text.startswith('Running OS / Kernel:'):
        p.text = 'Running OS / Kernel: Linux 3.X atau 4.X'
    elif p.text.startswith('OS Details :'):
        p.text = 'OS Details: Linux 3.2 - 4.14; fingerprint merupakan perkiraan Nmap.'
    elif p.text.startswith('Kesimpulan: konektivitas LAN'):
        p.text = 'Kesimpulan: discovery, full Nmap, layanan SSH, HTTP, iPerf3, uji UDP, dan uji TCP single-stream telah diverifikasi. Metrik ICMP 100 paket dan TCP multi-stream belum diuji ulang sehingga tidak digunakan sebagai kesimpulan final. Prioritas perbaikan adalah membatasi port 5201, menerapkan HTTPS, dan meminimalkan banner layanan.'
    elif p.text.startswith('Kesimpulan: discovery, full Nmap'):
        p.text = 'Kesimpulan: discovery, full Nmap, layanan SSH, HTTP, iPerf3, uji ICMP 100 paket, uji UDP, serta uji TCP single dan multi-stream telah diverifikasi. Prioritas perbaikan adalah membatasi port 5201, menerapkan HTTPS, dan meminimalkan banner layanan.'

doc.save(src)

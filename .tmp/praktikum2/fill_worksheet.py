from copy import deepcopy
from pathlib import Path

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Pt


SOURCE = Path("/home/apachersa/Downloads/Praktikum_2.docx")
OUTPUT = Path("artifacts/Praktikum-2-Network-Assessment/Praktikum_2.docx")


def set_paragraph(paragraph, text, bold_prefix=""):
    style = paragraph.style
    for run in list(paragraph.runs):
        paragraph._element.remove(run._element)
    paragraph.style = style
    if bold_prefix and text.startswith(bold_prefix):
        first = paragraph.add_run(bold_prefix)
        first.bold = True
        paragraph.add_run(text[len(bold_prefix):])
    else:
        paragraph.add_run(text)


def set_cell(cell, text, align=WD_ALIGN_PARAGRAPH.LEFT, size=8.5):
    cell.text = str(text)
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    for paragraph in cell.paragraphs:
        paragraph.alignment = align
        paragraph.paragraph_format.space_before = Pt(0)
        paragraph.paragraph_format.space_after = Pt(0)
        paragraph.paragraph_format.line_spacing = 1.0
        for run in paragraph.runs:
            run.font.size = Pt(size)
            run.font.name = "Arial"
            run._element.get_or_add_rPr().rFonts.set(qn("w:ascii"), "Arial")
            run._element.get_or_add_rPr().rFonts.set(qn("w:hAnsi"), "Arial")


def fill_rows(table, rows):
    for row_index, values in enumerate(rows, start=1):
        for col_index, value in enumerate(values):
            align = WD_ALIGN_PARAGRAPH.CENTER if col_index in (0, 4) else WD_ALIGN_PARAGRAPH.LEFT
            set_cell(table.rows[row_index].cells[col_index], value, align=align)


doc = Document(SOURCE)

# Jawaban analisis ARP dan fingerprint OS.
set_paragraph(
    doc.paragraphs[195],
    "Jawaban: ARP bekerja langsung pada Layer 2 dan wajib digunakan untuk menemukan MAC address tujuan di subnet lokal. Karena perangkat lokal harus menjawab ARP agar dapat berkomunikasi, hasilnya lebih cepat dan andal daripada ICMP yang dapat diblokir firewall.",
    bold_prefix="Jawaban:",
)
set_paragraph(
    doc.paragraphs[196],
    "Pada pengujian aktual, pemindaian selesai dalam 3,00 detik dan menemukan tiga host aktif: 192.168.10.1, 192.168.10.10, dan 192.168.10.20.",
)
set_paragraph(doc.paragraphs[201], "Device Type : General purpose / router")
set_paragraph(doc.paragraphs[202], "Running OS / Kernel : Linux 4.X atau 5.X")
set_paragraph(
    doc.paragraphs[203],
    "OS Details : Linux 4.15-5.19; fingerprint berupa perkiraan karena Server-Target berjalan sebagai container Linux.",
)
set_paragraph(
    doc.paragraphs[219],
    "Kesimpulan: konektivitas LAN, routing antarsegmen, NAT, DNS, discovery, serta layanan SSH, HTTP, dan iPerf3 berfungsi. Latensi, loss ICMP, jitter, dan loss UDP memenuhi ambang LAN. Prioritas perbaikan adalah membatasi port 5201, menerapkan HTTPS, mengurangi informasi versi pada banner, serta memperbaiki bottleneck atau mismatch duplex/emulasi karena throughput hanya 323-355 Mbps dengan retransmisi tinggi.",
)
doc.paragraphs[217].paragraph_format.page_break_before = True

# Tabel 12: pre-flight.
fill_rows(doc.tables[12], [
    ["1", "Default Gateway (Cisco)", "ping -c 2 192.168.10.1", "Tercapai", "0%", "Gateway aktif; RTT rata-rata 2,723 ms."],
    ["2", "Server-Target (Linux)", "ping -c 2 192.168.10.20", "Tercapai", "0%", "Server satu subnet dapat dijangkau; RTT rata-rata 1,627 ms."],
    ["3", "Internal-Host (Beda Subnet)", "ping -c 2 10.10.10.50", "Tercapai", "0%", "Routing melalui R1-GATEWAY berhasil; RTT rata-rata 3,337 ms."],
    ["4", "DNS Publik Internet", "ping -c 2 8.8.8.8", "Tercapai", "0%", "NAT/PAT WAN berhasil; RTT rata-rata 22,245 ms."],
    ["5", "Resolusi Domain (DNS)", "ping -c 2 google.com", "Tercapai", "0%", "Resolusi DNS berhasil; google.com dijangkau."],
])

# Tabel 13: asset discovery.
fill_rows(doc.tables[13], [
    ["1", "192.168.10.1", "AA:BB:CC:00:02:00", "Cisco IOL Router", "Default gateway dan router antarsegmen", "UP"],
    ["2", "192.168.10.10", "50:00:00:1A:00:00", "Linux virtual host", "Auditor-PC / scanner", "UP"],
    ["3", "192.168.10.20", "50:00:00:1D:00:00", "Linux virtual host", "Server-Target SSH, HTTP, iPerf3", "UP"],
    ["4", "Tidak ditemukan", "-", "-", "Tidak ada host LAN tambahan", "-"],
])

# Tabel 14: port, banner, dan risiko.
fill_rows(doc.tables[14], [
    ["22/tcp", "Open", "SSH", "OpenSSH 10.3 (protocol 2.0)", "Medium", "Celah: versi layanan terekspos dan akses administratif terbuka. Mitigasi: batasi sumber dengan ACL/firewall, gunakan kunci SSH, dan nonaktifkan login password/root."],
    ["80/tcp", "Open", "HTTP", "Praktikum2-HTTP/1.0", "Medium", "Celah: komunikasi web tanpa enkripsi dan banner terlihat. Mitigasi: aktifkan HTTPS/TLS, redirect HTTP ke HTTPS, dan minimalkan banner."],
    ["5201/tcp", "Open", "iPerf3", "iPerf3 testing daemon", "High", "Celah: layanan uji tanpa autentikasi dapat disalahgunakan untuk menghabiskan bandwidth. Mitigasi: izinkan hanya 192.168.10.10 atau hentikan layanan setelah audit."],
])

# Tabel 15: ICMP baseline.
fill_rows(doc.tables[15], [
    ["Minimum RTT", "0,235 ms", "< 1,0 ms", "Baik", "Respons minimum sangat rendah."],
    ["Average RTT", "1,300 ms", "< 2,0 ms", "Baik", "Rata-rata memenuhi ambang LAN."],
    ["Maximum RTT", "7,181 ms", "< 10,0 ms", "Baik", "Spike tertinggi masih di bawah ambang."],
    ["Packet Loss Rate", "0% (0/100)", "0,0%", "Baik", "Seluruh 100 paket diterima."],
])

# Tabel 16: UDP baseline.
fill_rows(doc.tables[16], [
    ["Target Bandwidth", "10,0 Mbps", "10,0 Mbits/sec", "Target tercapai selama 30 detik."],
    ["Jitter (Variasi Latensi)", "0,107 ms", "< 1,0 ms LAN / < 20 ms VoIP", "Sangat baik untuk trafik real-time."],
    ["Datagram Loss", "6 / 25.900 (0,023%)", "< 0,1%", "Memenuhi ambang; terjadi loss sangat kecil."],
])

# Tabel 17: TCP baseline.
fill_rows(doc.tables[17], [
    ["Single-Stream (1 aliran)", "1,24 GBytes", "355 Mbits/sec", "14.037", "35,5%"],
    ["Multi-Stream (4 aliran)", "1,13 GBytes", "323 Mbits/sec receiver", "27.551", "32,3%"],
])

# Tabel 18: kesimpulan dan action plan.
fill_rows(doc.tables[18], [
    ["1", "Keamanan Port / Layanan", "Port 5201 terbuka tanpa autentikasi dan dapat dipakai untuk konsumsi bandwidth.", "Tinggi", "Batasi TCP/UDP 5201 hanya dari 192.168.10.10 dan hentikan iPerf3 setelah audit."],
    ["2", "Enkripsi Komunikasi Web", "HTTP port 80 mengirimkan data tanpa enkripsi.", "Sedang", "Pasang TLS pada port 443 dan redirect HTTP ke HTTPS."],
    ["3", "Kerahasiaan Banner Sistem", "OpenSSH dan HTTP mengungkap versi layanan.", "Sedang", "Minimalkan banner, perbarui layanan, dan batasi akses administratif."],
    ["4", "Performa dan Throughput LAN", "Throughput 323-355 Mbps dengan retransmisi tinggi; di bawah target Gigabit.", "Tinggi", "Periksa mismatch duplex/emulasi IOL, beban host, MTU, dan ulangi baseline setelah perbaikan."],
])

OUTPUT.parent.mkdir(parents=True, exist_ok=True)
doc.save(OUTPUT)
print(OUTPUT)

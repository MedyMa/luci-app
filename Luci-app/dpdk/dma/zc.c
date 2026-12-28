// SPDX-License-Identifier: BSD-3-Clause
/* MT7988 NETSYS v3. One EAL worker owns both vdevs and shared rings.
 * The kernel is the sole MMIO writer. No CPU-side packet copy. */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <sys/mman.h>
#include <unistd.h>
#include <rte_cycles.h>
#include <rte_io.h>
#include <rte_ethdev.h>
#include <rte_pause.h>
#include "zc.h"
#include "zc_api.h"

struct loan {
    struct rte_mbuf_ext_shared_info ref;
    unsigned id;
};
static struct {
    struct zmem *m;
    int fd;
    unsigned users, base, offset, head, tail, release, count, spare;
    unsigned rx_id[Z_RX], free_id[Z_BUFS];
    struct loan loans[Z_BUFS];
    struct rte_mbuf *pending[Z_TX];
    int simulated, error, running, dirty;
    uint64_t last, progress;
} z;

static int command(int32_t op)
{
    if (z.simulated) {
        if (op != Z_SYNC) z.m->online = op == Z_START;
        return 0;
    }
    ssize_t n = write(z.fd, &op, sizeof(op));
    return n == sizeof(op) ? 0 : n < 0 ? -errno : -EIO;
}

static int map_uio(void)
{
    char path[96], name[64];
    for (unsigned i = 0; i < 256; i++) {
        snprintf(path, sizeof(path), "/sys/class/uio/uio%u/name", i);
        FILE *f = fopen(path, "r");
        if (!f) continue;
        int match = fgets(name, sizeof(name), f) && !strcmp(name, Z_NAME "\n");
        fclose(f);
        if (!match) continue;
        snprintf(path, sizeof(path), "/dev/uio%u", i);
        return open(path, O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    }
    errno = ENODEV;
    return -1;
}

static void recycle(void *ptr, void *opaque)
{
    struct loan *l = opaque;
    if (l->id >= Z_BUFS || z.spare >= Z_BUFS || ptr != z.m->buf[l->id]) {
        z.error = 1;
        return;
    }
    z.free_id[z.spare++] = l->id;
}

static void arm(unsigned i, unsigned id)
{
    struct zd *d = &z.m->rx[i];
    z.rx_id[i] = id;
    d->addr = Z_BUF_BUS(z.base, id);
    d->ctl = d->dst = d->meta = d->w6 = d->w7 = d->w8 = 0;
    rte_io_wmb();
    __atomic_store_n(&d->next, Z_LEN << 8, __ATOMIC_RELAXED);
    z.m->rx_cpu = i;
    z.head = (i + 1) % Z_RX;
    z.dirty = 1;
}

int zc_join(unsigned port, int sim, struct rte_ether_addr *addr)
{
    if (port > 1 || (z.users & (1u << port))) return -EINVAL;
    if (!z.users) {
        memset(&z, 0, sizeof(z));
        z.simulated = sim;
        z.fd = sim ? -1 : map_uio();
        if (!sim && z.fd < 0) return -errno;
        z.m = mmap(NULL, Z_BYTES, PROT_READ | PROT_WRITE,
                   sim ? MAP_PRIVATE | MAP_ANONYMOUS : MAP_SHARED, z.fd, 0);
        if (z.m == MAP_FAILED) {
            int err = errno;
            z.m = NULL;
            if (z.fd >= 0) close(z.fd);
            return -err;
        }
        if (sim) {
            z.m->base = 0x12000000;
            z.m->offset = 2;
            z.m->magic = Z_MAGIC;
        }
        z.base = z.m->base;
        z.offset = z.m->offset;
        if (z.m->magic != Z_MAGIC || (z.base & 63) || z.base > UINT32_MAX - (Z_BYTES-1) ||
            z.m->online || (z.offset != 0 && z.offset != 2)) {
            munmap(z.m, Z_BYTES);
            z.m = NULL;
            if (z.fd >= 0) close(z.fd);
            return -EPROTO;
        }
        for (unsigned i = 0; i < Z_BUFS; i++) {
            z.loans[i].id = i;
            z.loans[i].ref.free_cb = recycle;
            z.loans[i].ref.fcb_opaque = &z.loans[i];
            if (i < Z_RX) arm(i, i);
            else z.free_id[z.spare++] = i;
        }
        for (unsigned i = 0; i < Z_TX; i++) {
            z.m->tx[i].next = Z_TX_BUS(z.base, (i+1) % Z_TX);
            z.m->tx[i].ctl = Z_LAST | Z_OWN;
        }
        z.release = Z_TX - 1;
        z.m->release = z.m->done = Z_TX_BUS(z.base, z.release);
        z.m->tx_cpu = Z_TX_BUS(z.base, 0);
    }
    if (z.simulated != sim) return -EINVAL;
    z.users |= 1u << port;
    if (sim) rte_eth_random_addr(addr->addr_bytes);
    else memcpy(addr->addr_bytes, z.m->mac[port], 6);
    return 0;
}

int zc_start(void)
{
    if (z.users != 3 || z.running) return -1;
    rte_io_wmb();
    int rc = command(Z_START);
    if (!rc) {
        z.running = 1;
        z.last = rte_get_timer_cycles();
    }
    return rc;
}

void zc_leave(unsigned port)
{
    if (port > 1 || !(z.users & (1u << port))) return;
    if (z.running) {
        command(Z_STOP);
        z.running = 0;
    }
    z.users &= ~(1u << port);
    if (z.users) return;
    for (unsigned i = 0; i < Z_TX; i++)
        if (z.pending[i]) rte_pktmbuf_free(z.pending[i]);
    munmap(z.m, Z_BYTES);
    if (z.fd >= 0) close(z.fd);
    z.m = NULL;
}

static int reclaim(void)
{
    const unsigned end = z.m->done;
    if (!z_valid_tx(z.base, end)) return -1;
    rte_io_rmb();
    while (Z_TX_BUS(z.base, z.release) != end) {
        unsigned next = __atomic_load_n(&z.m->tx[z.release].next, __ATOMIC_RELAXED);
        if (!z_valid_tx(z.base, next) || !z.count) return -1;
        unsigned id = (next - Z_TX_BUS(z.base, 0)) / sizeof(struct zd);
        if (!z.pending[id]) return -1;
        if (!(__atomic_load_n(&z.m->tx[id].ctl, __ATOMIC_RELAXED) & Z_OWN)) break;
        rte_io_rmb();
        rte_pktmbuf_free(z.pending[id]);
        z.pending[id] = NULL;
        z.release = id;
        z.m->release = next;
        z.count--;
        z.progress = rte_get_timer_cycles();
        z.dirty = 1;
    }
    return 0;
}

int zc_poll(void)
{
    if (!z.running || z.error || !__atomic_load_n(&z.m->online, __ATOMIC_RELAXED)) return -1;
    uint64_t now = rte_get_timer_cycles();
    if (z.count && now - z.progress >= rte_get_timer_hz()) return -1;
    if (!z.dirty && now - z.last < rte_get_timer_hz() / (z.count ? 10000 : 10)) return 0;
    rte_io_wmb();
    int rc = command(Z_SYNC);
    if (rc) {fprintf(stderr, "DMA sync %d\n",rc); return -1;}
    z.dirty = 0;
    z.last = now;
    return reclaim();
}

uint16_t zc_rx(unsigned port, uint16_t eth_id, struct rte_mempool *pool,
               struct rte_mbuf **pkts, uint16_t cap, struct rte_eth_stats *st)
{
    uint16_t n = 0;
    if (!z.running || z.error) return 0;
    /* A single worker drains each burst before reading the other port. */
    unsigned room = Z_TX-2-z.count;
    if (cap > room) cap = room;
    for (unsigned scanned = 0; scanned < Z_RX && n < cap; scanned++) {
        unsigned i = z.head, id = z.rx_id[i];
        struct zd *d = &z.m->rx[i];
        unsigned ctl = __atomic_load_n(&d->next, __ATOMIC_RELAXED);
        if (!(ctl & Z_OWN)) break;
        rte_io_rmb();
        unsigned src = (d->meta >> 26) & 15, len = (ctl >> 8) & 65535;
        if (d->addr != Z_BUF_BUS(z.base,id) || (ctl & 15)) {
            z.error = 1;
            break;
        }
        if (!(ctl & Z_LAST) || len < 14 || len > 1522 || (src != 2 && src != 15)) {
            st->ierrors++;
            arm(i, id);
            continue;
        }
        if (src != (port ? 15u : 2u)) break;
        if (!z.spare) break;
        struct rte_mbuf *m = rte_pktmbuf_alloc(pool);
        if (!m) { st->rx_nombuf++; break; }
        struct loan *l = &z.loans[id];
        rte_mbuf_ext_refcnt_set(&l->ref, 1);
        rte_pktmbuf_attach_extbuf(m, z.m->buf[id], Z_BUF_BUS(z.base,id), Z_ROOM, &l->ref);
        m->data_off = z.offset;
        m->port = eth_id;
        m->pkt_len = m->data_len = len;
        pkts[n++] = m;
        st->ibytes += len;
        arm(i, z.free_id[--z.spare]);
    }
    st->ipackets += n;
    return n;
}

uint16_t zc_tx(unsigned port, struct rte_mbuf **pkts, uint16_t cap,
               struct rte_eth_stats *st)
{
    uint16_t n = 0;
    if (!z.running || z.error) return 0;
    while (n < cap && z.count < Z_TX - 2) {
        unsigned i = z.tail;
        if (i == z.release || z.pending[i]) break;
        struct zd *d = &z.m->tx[i];
        unsigned next = d->next;
        if (!z_valid_tx(z.base, next) || !(d->ctl & Z_OWN) || next == Z_TX_BUS(z.base,i)) {
            z.error = 1;
            break;
        }
        struct rte_mbuf *m = pkts[n];
        uintptr_t off = (uintptr_t)m->buf_addr - (uintptr_t)&z.m->buf[0][0];
        if (off >= sizeof(z.m->buf) || off % Z_ROOM || !RTE_MBUF_HAS_EXTBUF(m) ||
            m->shinfo != &z.loans[off/Z_ROOM].ref || m->nb_segs != 1 ||
            m->data_len != m->pkt_len || m->data_len < 14 || m->data_len > 1522 ||
            m->data_off + m->data_len > Z_ROOM || rte_mbuf_refcnt_read(m) != 1 ||
            rte_mbuf_ext_refcnt_read(m->shinfo) != 1) {
            st->oerrors++;
            break;
        }
        d->addr = Z_BUF_BUS(z.base,off/Z_ROOM) + m->data_off;
        d->dst = (1u<<30) | ((port+1u)<<16) | ((port ? 15u : 2u)<<8);
        d->meta = d->w6 = d->w7 = d->w8 = 0;
        z.pending[i] = m;
        st->obytes += m->pkt_len;
        rte_io_wmb();
        __atomic_store_n(&d->ctl, Z_LAST | ((unsigned)m->data_len<<8), __ATOMIC_RELAXED);
        z.m->tx_cpu = next;
        z.tail = (next - Z_TX_BUS(z.base,0)) / sizeof(struct zd);
        if (!z.count) z.progress = rte_get_timer_cycles();
        z.count++;
        z.dirty = 1;
        n++;
    }
    st->opackets += n;
    return n;
}

int zc_online(void)
{
    return z.running && z.m && __atomic_load_n(&z.m->online, __ATOMIC_RELAXED);
}

/* Synthetic DMA events use the actual PMD, mbufs, descriptors and recycling. */
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "DMA check failed at %d: %s\n", __LINE__, #x); return 1; } } while (0)
int zc_test(const uint16_t *ports)
{
    struct rte_mbuf *m;
    CHECK(z.simulated && !zc_start());
    for (unsigned seq=0; seq<8192; seq++) {
        unsigned in = (seq ^ (seq>>3)) & 1, out = 1-in;
        unsigned slot = z.rx_id[z.head], send = z.tail;
        struct zd *r = z.m->rx+z.head, *t = z.m->tx+send;
        unsigned len = 60+(seq*31)%1463;
        uint8_t *data = z.m->buf[slot] + z.offset;
        CHECK(r->addr==Z_BUF_BUS(z.base,slot) && r->next==(Z_LEN<<8));
        for (unsigned i=0;i<len;i++) data[i] = (uint8_t)(seq+i*17);
        r->meta = (in?15u:2u)<<26;
        r->next = Z_OWN | Z_LAST | (len<<8);
        CHECK(!rte_eth_rx_burst(ports[out],0,&m,1));
        CHECK(rte_eth_rx_burst(ports[in],0,&m,1)==1);
        CHECK(rte_pktmbuf_mtod(m,uint8_t*)==data && m->pkt_len==len);
        CHECK(r->addr!=Z_BUF_BUS(z.base,slot));
        CHECK(rte_eth_tx_burst(ports[out],0,&m,1)==1);
        CHECK(t->addr==Z_BUF_BUS(z.base,slot)+z.offset && t->ctl==(Z_LAST|(len<<8)));
        CHECK(((t->dst>>8)&15)==(out?15u:2u));
        for (unsigned i=0;i<len;i++) CHECK(data[i]==(uint8_t)(seq+i*17));
        CHECK(!zc_poll());
        CHECK(z.count==(seq%128)+1);
        if ((seq%128)==127) {
            /* DRX advance without OWN is not yet a completion. */
            z.m->done = Z_TX_BUS(z.base,send);
            CHECK(!reclaim() && z.count==128);
            unsigned i=(send+Z_TX-127)%Z_TX;
            for (unsigned n=0;n<128;n++,i=(i+1)%Z_TX) {
                CHECK(z.pending[i] && !(z.m->tx[i].ctl & Z_OWN));
                z.m->tx[i].ctl |= Z_OWN;
            }
            CHECK(!reclaim() && !z.count && z.spare==Z_BUFS-Z_RX);
        }
    }
    /* Fill up to the controller's two reserved descriptors. Leave the next
     * RX buffer posted until at least one TX completion is visible. */
    for (unsigned seq=0; seq<Z_TX-2; seq++) {
        struct zd *d=z.m->rx+z.head;
        d->meta=2u<<26;
        d->next=Z_OWN|Z_LAST|(128u<<8);
        CHECK(rte_eth_rx_burst(ports[0],0,&m,1)==1);
        CHECK(rte_eth_tx_burst(ports[1],0,&m,1)==1);
    }
    struct zd *blocked=z.m->rx+z.head;
    blocked->meta=2u<<26;
    blocked->next=Z_OWN|Z_LAST|(128u<<8);
    CHECK(!rte_eth_rx_burst(ports[0],0,&m,1) && z.count==Z_TX-2);
    CHECK(!zc_poll());
    CHECK(z.pending[0] && z.pending[1] && z.pending[2]);
    /* Hardware can return queue 2 before queue 1. Follow the release list,
     * independent of submission order. */
    z.m->tx[z.release].next=Z_TX_BUS(z.base,1);
    z.m->tx[1].next=Z_TX_BUS(z.base,0);
    z.m->tx[0].next=Z_TX_BUS(z.base,2);
    z.m->tx[1].ctl|=Z_OWN;
    z.m->done=Z_TX_BUS(z.base,1);
    CHECK(!reclaim() && !z.pending[1] && z.pending[0] && z.pending[2]);
    CHECK(rte_eth_rx_burst(ports[0],0,&m,1)==1);
    rte_pktmbuf_free(m);
    for (unsigned i=0; i<Z_TX-2;i++) z.m->tx[i].ctl|=Z_OWN;
    z.m->done=Z_TX_BUS(z.base,Z_TX-3);
    CHECK(!reclaim() && !z.count && z.spare==Z_BUFS-Z_RX);
    for (unsigned bad=0; bad<4; bad++) {
        struct zd *r = z.m->rx+z.head;
        r->meta = (bad==0?8u:2u)<<26;
        r->next = Z_OWN | (bad==1?0:Z_LAST) | ((bad==2?13u:bad==3?1523u:100u)<<8);
        CHECK(!rte_eth_rx_burst(ports[0],0,&m,1));
    }
    struct rte_eth_stats st;
    CHECK(!rte_eth_stats_get(ports[0],&st) && st.ierrors==4);
    z.m->done = Z_TX_BUS(z.base,0)+1;
    CHECK(reclaim()<0);
    z.m->done = Z_TX_BUS(z.base,Z_TX);
    CHECK(reclaim()<0);
    z.m->done = Z_TX_BUS(z.base,0);
    CHECK(reclaim()<0);
    z.m->done = z.m->release;
    z.count = 1;
    z.progress = rte_get_timer_cycles()-2*rte_get_timer_hz();
    CHECK(zc_poll()<0);
    z.count = 0;
    z.m->online = 0;
    CHECK(zc_poll()<0);
    fputs("PASS TX capacity, reordered release, stale/invalid pointers, stalled TX, offline\n", stderr);
    puts("{\"passed\":true,\"backend\":\"net_mt7988_dma simulated DMA\",\"zero_copy_frames\":8192}");
    return 0;
}

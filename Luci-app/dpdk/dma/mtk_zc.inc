// SPDX-License-Identifier: GPL-2.0-only
/* Included after mtk_stop_dma. An exclusive owner for a dedicated test DT.
 * Only trusted CAP_SYS_RAWIO clients: writable DMA descriptors are privileged.
 * Register writes, resource lifetime, link management and quiesce stay here.
 */
#include <linux/uio_driver.h>
#include <linux/security.h>
#include <linux/nsproxy.h>
#include <net/net_namespace.h>
#include <linux/of.h>
#include <linux/sched/signal.h>
#include "zc.h"

#define Z_FQ 512
struct zscratch {
	struct zd fq[Z_FQ], qr[Z_RX];
	u8 space[Z_FQ + Z_RX][Z_ROOM] __aligned(64);
};
struct mtk_zc {
	struct uio_info info;
	struct mtk_eth *eth;
	struct zmem *mem;
	struct zscratch *scratch;
	dma_addr_t bus, aux;
	bool opened, active, poisoned, mapped, used;
	unsigned int links;
	unsigned long expires;
	struct delayed_work watchdog;
};

static bool z_idle(struct mtk_eth *eth)
{
	const struct mtk_reg_map *r = eth->soc->reg_map;
	u32 mask = MTK_TX_DMA_BUSY | MTK_RX_DMA_BUSY | MTK_TX_DMA_EN | MTK_RX_DMA_EN;

	return !((mtk_r32(eth, r->qdma.glo_cfg) | mtk_r32(eth, r->pdma.glo_cfg)) & mask);
}

static void z_halt(struct mtk_zc *z)
{
	struct mtk_eth *eth = z->eth;
	const struct mtk_reg_map *r = eth->soc->reg_map;

	ASSERT_RTNL();
	if (!z->active)
		return;
	z->active = false;
	WRITE_ONCE(z->mem->online, 0);
	mtk_gdm_config(eth, 1, MTK_GDMA_DROP_ALL);
	mtk_gdm_config(eth, 2, MTK_GDMA_DROP_ALL);
	mtk_stop_dma(eth, r->pdma.glo_cfg);
	mtk_stop_dma(eth, r->qdma.glo_cfg);
	if (!z_idle(eth)) {
		z->poisoned = true;
		dev_err(eth->dev, "R4 DMA busy after stop, quarantining buffers until reboot\n");
	}
}

/* A parent reset, a foreign ring or a disabled DMA engine invalidates
 * the lease. Do not write any more producer indices in that state. */
static bool z_owns(struct mtk_zc *z)
{
	struct mtk_eth *eth = z->eth;
	const struct mtk_reg_map *r = eth->soc->reg_map;
	u32 enable = MTK_RX_DMA_EN | MTK_TX_DMA_EN;

	return !refcount_read(&eth->dma_refcnt) && eth->dma_dev == eth->dev &&
	       (mtk_r32(eth, r->pdma.glo_cfg) & enable) == MTK_RX_DMA_EN &&
	       (mtk_r32(eth, r->qdma.glo_cfg) & enable) == enable &&
	       mtk_r32(eth, r->pdma.rx_ptr) == z->bus + offsetof(struct zmem, rx) &&
	       mtk_r32(eth, r->pdma.rx_cnt_cfg) == Z_RX &&
	       mtk_r32(eth, r->qdma.rx_ptr) == z->aux + offsetof(struct zscratch, qr) &&
	       mtk_r32(eth, r->qdma.rx_cnt_cfg) == Z_RX &&
	       z_valid_tx(z->bus, mtk_r32(eth, r->qdma.ctx_ptr)) &&
	       z_valid_tx(z->bus, mtk_r32(eth, r->qdma.crx_ptr));
}

static bool z_carrier(struct mtk_zc *z)
{
	return netif_carrier_ok(z->eth->netdev[1]) &&
	       netif_carrier_ok(z->eth->netdev[2]);
}

static void z_watch(struct work_struct *work)
{
	struct mtk_zc *z = container_of(to_delayed_work(work), struct mtk_zc, watchdog);

	rtnl_lock();
	if (z->active) {
		if (!z_owns(z))
			z->poisoned = true;
		if (z->poisoned || !z_carrier(z) || time_after_eq(jiffies, z->expires))
			z_halt(z);
		else
			schedule_delayed_work(&z->watchdog, HZ / 4);
	}
	rtnl_unlock();
}

static void z_program(struct mtk_zc *z)
{
	struct mtk_eth *eth = z->eth;
	const struct mtk_reg_map *r = eth->soc->reg_map;
	struct zscratch *s = z->scratch;
	u32 fq = z->aux, qr = fq + offsetof(struct zscratch, qr);
	u32 buf = fq + offsetof(struct zscratch, space);
	u32 first = Z_TX_BUS(z->bus, 0), last = Z_TX_BUS(z->bus, Z_TX - 1);
	u32 val, i;

	/* No kernel NAPI, RSS, LRO, WED or PPE forwarding on this controller. */
	mtk_tx_irq_disable(eth, ~0U);
	mtk_rx_irq_disable(eth, ~0U);
	mtk_rss_uninit(eth);
	mtk_w32(eth, 0, r->pdma.lro_ctrl_dw0);
	for (i = 0; i < Z_FQ; i++) {
		s->fq[i].addr = buf + i * Z_ROOM;
		s->fq[i].next = fq + (i + 1) * sizeof(struct zd);
		s->fq[i].ctl = Z_ROOM << 8;
	}
	for (i = 0; i < Z_RX; i++) {
		s->qr[i].addr = buf + (Z_FQ + i) * Z_ROOM;
		s->qr[i].next = Z_LEN << 8;
	}
	dma_wmb();
	mtk_w32(eth, fq, r->qdma.fq_head);
	mtk_w32(eth, fq + (Z_FQ - 1) * sizeof(struct zd), r->qdma.fq_tail);
	mtk_w32(eth, (Z_FQ << 16) | Z_FQ, r->qdma.fq_count);
	mtk_w32(eth, Z_ROOM << 16, r->qdma.fq_blen);
	mtk_w32(eth, first, r->qdma.ctx_ptr);
	mtk_w32(eth, first, r->qdma.dtx_ptr);
	mtk_w32(eth, last, r->qdma.crx_ptr);
	mtk_w32(eth, last, r->qdma.drx_ptr);
	mtk_w32(eth, 0, r->qdma.page);
	for (i = 0; i < MTK_QDMA_NUM_QUEUES; i++) {
		mtk_w32(eth, (QDMA_RES_THRES << 8) | QDMA_RES_THRES,
			r->qdma.qtx_cfg + i * MTK_QTX_OFFSET);
		mtk_w32(eth, MTK_QTX_SCH_MIN_RATE_EN | MTK_QTX_SCH_LEAKY_BUCKET_SIZE |
			FIELD_PREP(MTK_QTX_SCH_MIN_RATE_MAN, 1) |
			FIELD_PREP(MTK_QTX_SCH_MIN_RATE_EXP, 4),
			r->qdma.qtx_sch + i * MTK_QTX_OFFSET);
	}
	val = MTK_QDMA_TX_SCH_MAX_WFQ;
	mtk_w32(eth, val | (val << 16), r->qdma.tx_sch_rate);
	mtk_w32(eth, val | (val << 16), r->qdma.tx_sch_rate + 4);
	mtk_w32(eth, FC_THRES_DROP_MODE | FC_THRES_DROP_EN | FC_THRES_MIN, r->qdma.fc_th);
	mtk_w32(eth, 0, r->qdma.hred);
	mtk_w32(eth, qr, r->qdma.rx_ptr);
	mtk_w32(eth, Z_RX, r->qdma.rx_cnt_cfg);
	mtk_w32(eth, MTK_PST_DRX_IDX_CFG(0), r->qdma.rst_idx);
	mtk_w32(eth, Z_RX - 1, r->qdma.qcrx_ptr);
	mtk_w32(eth, z->bus + offsetof(struct zmem, rx), r->pdma.rx_ptr);
	mtk_w32(eth, Z_RX, r->pdma.rx_cnt_cfg);
	mtk_w32(eth, MTK_PST_DRX_IDX_CFG(0), r->pdma.rst_idx);
	mtk_w32(eth, Z_RX - 1, r->pdma.pcrx_ptr);
	val = mtk_r32(eth, r->qdma.glo_cfg) & ~MTK_RESV_BUF_MASK;
	val |= MTK_TX_DMA_EN | MTK_RX_DMA_EN | MTK_TX_BT_32DWORDS | MTK_NDP_CO_PRO |
	       MTK_RX_2B_OFFSET | MTK_TX_WB_DDONE | MTK_MUTLI_CNT | MTK_RESV_BUF |
	       MTK_WCOMP_EN | MTK_DMAD_WR_WDONE | MTK_CHK_DDONE_EN;
	mtk_w32(eth, val, r->qdma.glo_cfg);
	val = mtk_r32(eth, r->pdma.glo_cfg) & ~(MTK_RX_2B_OFFSET | MTK_RX_DMA_LRO_EN);
	if (NET_IP_ALIGN == 2)
		val |= MTK_RX_2B_OFFSET;
	mtk_w32(eth, val | MTK_RX_DMA_EN | MTK_RX_BT_32DWORDS | MTK_MULTI_EN,
		r->pdma.glo_cfg);
	mtk_gdm_config(eth, 1, MTK_GDMA_TO_PDMA);
	mtk_gdm_config(eth, 2, MTK_GDMA_TO_PDMA);
	z->active = true;
	z->expires = jiffies + 2 * HZ;
	WRITE_ONCE(z->mem->online, 1);
	schedule_delayed_work(&z->watchdog, HZ / 4);
}

static void z_release(struct mtk_zc *z)
{
	struct mtk_eth *eth = z->eth;

	/* Ownership may have changed since the last watchdog poll. Never
	 * recycle descriptors after an unexpected controller reset. */
	if (z->active && !z_owns(z))
		z->poisoned = true;
	z_halt(z);
	while (z->links) {
		struct mtk_mac *mac = eth->mac[z->links--];

		phylink_stop(mac->phylink);
		phylink_disconnect_phy(mac->phylink);
	}
	if (!z->poisoned) {
		if (z->mem)
			dma_free_coherent(eth->dev, Z_BYTES, z->mem, z->bus);
		if (z->scratch)
			dma_free_coherent(eth->dev, sizeof(*z->scratch), z->scratch, z->aux);
	}
	z->mem = NULL;
	z->scratch = NULL;
	z->opened = z->mapped = z->used = false;
}

static bool z_privileged(void)
{
	return capable(CAP_SYS_RAWIO) && capable(CAP_NET_ADMIN) &&
	       !security_locked_down(LOCKDOWN_DEV_MEM);
}

static int z_open(struct uio_info *u, struct inode *inode)
{
	struct mtk_zc *z = u->priv;
	struct mtk_eth *eth = z->eth;
	int i, err = -EBUSY;

	if (!z_privileged() || task_ppid_nr(current) != 1 ||
	    !net_eq(current->nsproxy->net_ns, &init_net))
		return -EPERM;
	rtnl_lock();
	if (z->opened || z->poisoned || !z_idle(eth) || eth->dma_dev != eth->dev ||
	    refcount_read(&eth->dma_refcnt) || test_bit(MTK_STOPPING, &eth->state) ||
	    test_bit(MTK_RESETTING, &eth->state))
		goto out;
	for (i = 1; i <= 2; i++) {
		struct net_device *dev = eth->netdev[i];

		if (!dev || netif_running(dev) || netdev_has_any_upper_dev(dev) ||
		    netdev_uses_dsa(dev) || dev->mtu != ETH_DATA_LEN || eth->mux[i])
			goto out;
	}
	err = -ENOMEM;
	z->mem = dma_alloc_coherent(eth->dev, Z_BYTES, &z->bus, GFP_KERNEL);
	z->scratch = dma_alloc_coherent(eth->dev, sizeof(*z->scratch), &z->aux, GFP_KERNEL);
	if (!z->mem || !z->scratch || upper_32_bits(z->bus + Z_BYTES - 1) ||
	    upper_32_bits(z->aux + sizeof(*z->scratch) - 1))
		goto fail;
	memset(z->mem, 0, Z_BYTES);
	memset(z->scratch, 0, sizeof(*z->scratch));
	z->mem->base = z->bus;
	z->mem->offset = NET_IP_ALIGN == 2 ? 2 : 0;
	z->mem->magic = Z_MAGIC;
	for (i = 1; i <= 2; i++) {
		struct mtk_mac *mac = eth->mac[i];

		ether_addr_copy(z->mem->mac[i - 1], eth->netdev[i]->dev_addr);
		mtk_gdm_config(eth, i, MTK_GDMA_DROP_ALL);
		err = phylink_of_phy_connect(mac->phylink, mac->of_node, 0);
		if (err)
			goto fail;
		phylink_start(mac->phylink);
		z->links++;
	}
	z->opened = true;
	goto out;
fail:
	z_release(z);
out:
	rtnl_unlock();
	return err;
}

static int z_close(struct uio_info *u, struct inode *inode)
{
	rtnl_lock();
	z_release(u->priv);
	rtnl_unlock();
	return 0;
}

static int z_mmap(struct uio_info *u, struct vm_area_struct *vma)
{
	struct mtk_zc *z = u->priv;
	int err;

	if (!z_privileged() || !z->opened || z->mapped || vma->vm_pgoff ||
	    !(vma->vm_flags & VM_SHARED) || vma->vm_flags & VM_EXEC ||
	    vma->vm_end - vma->vm_start != Z_BYTES)
		return -EINVAL;
	vm_flags_set(vma, VM_DONTCOPY | VM_DONTEXPAND | VM_DONTDUMP);
	vm_flags_clear(vma, VM_MAYEXEC);
	err = dma_mmap_coherent(z->eth->dev, vma, z->mem, z->bus, Z_BYTES);
	z->mapped = !err;
	return err;
}

static int z_cmd(struct uio_info *u, s32 cmd)
{
	struct mtk_zc *z = u->priv;
	struct mtk_eth *eth = z->eth;
	const struct mtk_reg_map *r = eth->soc->reg_map;
	struct zmem *m = z->mem;
	u32 rx, tx, rel, done, i;
	int err = -EINVAL;

	if (!z_privileged() || !z->mapped)
		return -EPERM;
	rtnl_lock();
	if (cmd == Z_STOP) {
		if (z->active && !z_owns(z))
			z->poisoned = true;
		z_halt(z);
		err = z->poisoned ? -EIO : 0;
		goto out;
	}
	if (test_bit(MTK_STOPPING, &eth->state) || z->poisoned ||
	    test_bit(MTK_RESETTING, &eth->state)) {
		err = -ESHUTDOWN;
		goto fail;
	}
	if (cmd == Z_START && !z->active && !z->used && z_idle(eth)) {
		if (eth->dma_dev != eth->dev || refcount_read(&eth->dma_refcnt))
			goto out;
		for (i = 1; i <= 2; i++) {
			struct net_device *dev = eth->netdev[i];

			if (!dev || netif_running(dev) || netdev_has_any_upper_dev(dev) ||
			    netdev_uses_dsa(dev) || dev->mtu != ETH_DATA_LEN || eth->mux[i])
				goto out;
		}
		if (READ_ONCE(m->rx_cpu) != Z_RX - 1 ||
		    READ_ONCE(m->tx_cpu) != Z_TX_BUS(z->bus, 0) ||
		    READ_ONCE(m->release) != Z_TX_BUS(z->bus, Z_TX - 1))
			goto out;
		if (!z_carrier(z)) {
			err = -EAGAIN;
			goto out;
		}
		for (i = 0; i < Z_RX; i++)
			if (READ_ONCE(m->rx[i].addr) != Z_BUF_BUS(z->bus, i) ||
			    READ_ONCE(m->rx[i].next) != Z_LEN << 8)
				goto out;
		for (i = 0; i < Z_TX; i++)
			if (READ_ONCE(m->tx[i].next) != Z_TX_BUS(z->bus, (i + 1) % Z_TX) ||
			    READ_ONCE(m->tx[i].ctl) != (Z_OWN | Z_LAST))
				goto out;
		z->used = true;
		z_program(z);
		if (!z_owns(z)) {
			z->poisoned = true;
			err = -EIO;
			goto fail;
		}
		err = 0;
		goto out;
	}
	if (cmd != Z_SYNC || !z->active)
		goto fail;
	if (!z_owns(z)) {
		z->poisoned = true;
		err = -EIO;
		goto fail;
	}
	if (!z_carrier(z) || time_after_eq(jiffies, z->expires)) {
		err = -ENETDOWN;
		goto fail;
	}
	rx = READ_ONCE(m->rx_cpu);
	tx = READ_ONCE(m->tx_cpu);
	rel = READ_ONCE(m->release);
	if (rx >= Z_RX || !z_valid_tx(z->bus, tx) || !z_valid_tx(z->bus, rel))
		goto fail;
	dma_wmb();
	mtk_w32(eth, rx, r->pdma.pcrx_ptr);
	mtk_w32(eth, rel, r->qdma.crx_ptr);
	mtk_w32(eth, tx, r->qdma.ctx_ptr);
	done = mtk_r32(eth, r->qdma.drx_ptr);
	if (!z_valid_tx(z->bus, done)) {
		z->poisoned = true;
		err = -EIO;
		goto fail;
	}
	dma_rmb();
	WRITE_ONCE(m->done, done);
	z->expires = jiffies + 2 * HZ;
	err = 0;
	goto out;
fail:
	z_halt(z);
out:
	rtnl_unlock();
	return err;
}

static bool z_conflict(void)
{
	static const char * const incompatible[] = {
		"mediatek,mtk-hnat_v5", "mediatek,npu", "mediatek,pce",
		"mediatek,wed", "mediatek,wed2", "mediatek,wed3",
		"mediatek,wed-wdma", "mediatek,wed_pcie",
	};
	struct device_node *np;
	int i;

	for (i = 0; i < ARRAY_SIZE(incompatible); i++) {
		for_each_compatible_node(np, NULL, incompatible[i]) {
			if (of_device_is_available(np)) {
				of_node_put(np);
				return true;
			}
		}
	}
	return false;
}

static int z_register(struct mtk_eth *eth)
{
	struct mtk_zc *z;
	int rc;

	BUILD_BUG_ON(sizeof(struct zmem) > Z_BYTES);
	BUILD_BUG_ON(sizeof(struct zd) != sizeof(struct mtk_tx_dma_v2));
	BUILD_BUG_ON(sizeof(struct zd) != sizeof(struct mtk_rx_dma_v2));
	BUILD_BUG_ON(PSE_GDM2_PORT != 2 || PSE_GDM3_PORT != 15);
	if (z_conflict() || eth->netdev[0] || !eth->netdev[1] || !eth->netdev[2] ||
	    eth->soc->caps != MT7988_CAPS || eth->soc->tx.dma_len_offset != 8 ||
	    eth->soc->rx.dma_len_offset != 8)
		return -EINVAL;
	z = devm_kzalloc(eth->dev, sizeof(*z), GFP_KERNEL);
	if (!z)
		return -ENOMEM;
	INIT_DELAYED_WORK(&z->watchdog, z_watch);
	z->eth = eth;
	z->info.name = Z_NAME;
	z->info.version = "1";
	z->info.priv = z;
	z->info.mem[0].memtype = UIO_MEM_IOVA;
	z->info.mem[0].size = Z_BYTES;
	z->info.mem[0].name = "queue";
	z->info.irq = UIO_IRQ_CUSTOM;
	z->info.open = z_open;
	z->info.release = z_close;
	z->info.mmap = z_mmap;
	z->info.irqcontrol = z_cmd;
	eth->zc = z;
	rc = uio_register_device(eth->dev, &z->info);
	if (rc)
		eth->zc = NULL;
	return rc;
}

static void z_remove(struct mtk_eth *eth)
{
	struct mtk_zc *z = eth->zc;

	if (!z)
		return;
	/* UIO serializes callbacks with unregister. Open VMAs may outlive
	 * platform unbind. Never recycle their storage in this case. */
	uio_unregister_device(&z->info);
	rtnl_lock();
	if (z->opened) {
		z->poisoned = true;
		z_release(z);
	}
	rtnl_unlock();
	cancel_delayed_work_sync(&z->watchdog);
}

sources = files('main.c', 'sample.c', 'flow.c', 'pmd.c', 'filter.c')
deps = ['ethdev', 'bus_vdev', 'net_af_packet']
cflags += ['-DALLOW_INTERNAL_API', '-DMTK_AF_PACKET_RX_FD']
includes += include_directories('../../drivers/bus/vdev', '../../lib/ethdev')

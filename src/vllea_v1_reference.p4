/*
 * Compile-oriented reconstruction of the VLLEA V1 data plane described in
 * the paper. This is not the unavailable original source and must not be used
 * as evidence of bit-for-bit equivalence or original resource allocation.
 */
#include <core.p4>
#include <tna.p4>
#include "headers.p4"
#include "common/util.p4"

#ifndef VLLEA_LINK_CAPACITY
#define VLLEA_LINK_CAPACITY 10000
#endif

#ifndef VLLEA_LUT_ENTRIES
#define VLLEA_LUT_ENTRIES 4096
#endif

/* Physical front-panel experiments use dev port 2 by default.  Define this
 * as the ASIC PCIe CPU port when running the no-cable internal packet test. */
#ifndef VLLEA_RDMA_RETURN_PORT
#define VLLEA_RDMA_RETURN_PORT 2
#endif

/* Optional no-cable physical-ASIC adapter.  The default disabled value keeps
 * the model/front-panel program unchanged.  A CPU test build sends generated
 * packets through an internal recirculation port; their second pass is then
 * forwarded unchanged to the PCIe CPU port for packet-manager capture. */
#ifndef VLLEA_PCIE_RECIRC_PORT
#define VLLEA_PCIE_RECIRC_PORT 511
#endif

#ifndef VLLEA_PCIE_CPU_PORT
#define VLLEA_PCIE_CPU_PORT 511
#endif

#define VLLEA_TIME_WHEEL_SLOTS 65536
#define VLLEA_SLOT_STRIDE_SHIFT 16
#define VLLEA_RECORD_STRIDE_SHIFT 11
#define VLLEA_RECORDS_PER_SLOT 32

parser SwitchIngressParser(
    packet_in packet,
    out headers_t hdr,
    out metadata_t meta,
    out ingress_intrinsic_metadata_t ig_intr_md)
{
    TofinoIngressParser() tofino_parser;

    state start {
        tofino_parser.apply(packet, ig_intr_md);
        packet.extract(hdr.ethernet);
        transition select(hdr.ethernet.ether_type) {
            ETHERTYPE_LINK_SHIM: parse_link_shim;
            ETHERTYPE_TIMER: parse_timer;
            ETHERTYPE_ROCE: parse_grh;
            ETHERTYPE_IPV4: parse_ipv4;
            default: accept;
        }
    }

    state parse_link_shim {
        packet.extract(hdr.link_shim);
        packet.extract(hdr.inner_ethernet);
        transition select(hdr.link_shim.inner_ether_type) {
            ETHERTYPE_IPV4: parse_ipv4;
            default: accept;
        }
    }

    state parse_timer {
        packet.extract(hdr.timer);
        packet.extract(hdr.timer_padding);
        transition accept;
    }

    state parse_grh {
        packet.extract(hdr.grh);
        transition parse_bth;
    }

    state parse_bth {
        packet.extract(hdr.bth);
        transition select(hdr.bth.opcode) {
            RDMA_WRITE_ONLY: parse_reth;
            RDMA_READ_REQUEST: parse_reth;
            RDMA_READ_RESPONSE_ONLY: parse_aeth;
            RDMA_ACKNOWLEDGE: parse_aeth_only;
            default: accept;
        }
    }

    state parse_reth {
        packet.extract(hdr.reth);
        transition select(hdr.bth.opcode) {
            RDMA_WRITE_ONLY: parse_context;
            default: accept;
        }
    }

    state parse_aeth {
        packet.extract(hdr.aeth);
        transition parse_context;
    }

    state parse_aeth_only {
        packet.extract(hdr.aeth);
        transition accept;
    }

    state parse_context {
        packet.extract(hdr.context);
        transition parse_inner_ethernet;
    }

    state parse_inner_ethernet {
        packet.extract(hdr.inner_ethernet);
        transition select(hdr.inner_ethernet.ether_type) {
            ETHERTYPE_IPV4: parse_ipv4;
            default: accept;
        }
    }

    state parse_ipv4 {
        packet.extract(hdr.ipv4);
        transition select(hdr.ipv4.protocol) {
            IP_PROTOCOL_UDP: parse_udp;
            default: accept;
        }
    }

    state parse_udp {
        packet.extract(hdr.udp);
        transition accept;
    }
}

control SwitchIngress(
    inout headers_t hdr,
    inout metadata_t meta,
    in ingress_intrinsic_metadata_t ig_intr_md,
    in ingress_intrinsic_metadata_from_parser_t ig_prsr_md,
    inout ingress_intrinsic_metadata_for_deparser_t ig_dprsr_md,
    inout ingress_intrinsic_metadata_for_tm_t ig_tm_md)
{
    Random<bit<32>>() loss_rng;
    Meter<bit<24>>(VLLEA_LINK_CAPACITY, MeterType_t.BYTES) rate_meter;

    Register<bit<16>, bit<1>>(1, 0) front_slot_register;
    Register<bit<32>, bit<1>>(1, 0) slot_boundary_register;
    Register<bit<32>, bit<24>>(VLLEA_LINK_CAPACITY, 0) psn_register;
    Register<bit<32>, bit<24>>(VLLEA_LINK_CAPACITY, 0) last_seen_register;
    Register<bit<32>, bit<24>>(VLLEA_LINK_CAPACITY, 0) token_register;
    Register<bit<8>, bit<16>>(VLLEA_TIME_WHEEL_SLOTS, 0)
        slot_write_index_register;
    Register<bit<8>, bit<16>>(VLLEA_TIME_WHEEL_SLOTS, 0)
        slot_read_index_register;
    Register<bit<8>, bit<16>>(VLLEA_TIME_WHEEL_SLOTS, 0)
        slot_record_count_register;

    RegisterAction<bit<16>, bit<1>, bit<16>>(front_slot_register)
        read_front_slot = {
        void apply(inout bit<16> value, out bit<16> result) {
            result = value;
        }
    };

    RegisterAction<bit<16>, bit<1>, bit<16>>(front_slot_register)
        advance_front_slot = {
        void apply(inout bit<16> value, out bit<16> result) {
            value = value + 1;
            result = value;
        }
    };

    RegisterAction<bit<32>, bit<1>, bit<32>>(slot_boundary_register)
        advance_slot_boundary = {
        void apply(inout bit<32> value, out bit<32> result) {
            value = value + 10000;
            result = value;
        }
    };

    RegisterAction<bit<32>, bit<24>, bit<32>>(psn_register)
        allocate_psn = {
        void apply(inout bit<32> value, out bit<32> result) {
            result = value;
            value = value + 1;
        }
    };

    RegisterAction<bit<8>, bit<16>, bit<1>>(slot_record_count_register)
        reserve_slot_record = {
        void apply(inout bit<8> value, out bit<1> result) {
            if (value < VLLEA_RECORDS_PER_SLOT) {
                value = value + 1;
                result = 1;
            } else {
                result = 0;
            }
        }
    };

    RegisterAction<bit<8>, bit<16>, bit<1>>(slot_record_count_register)
        consume_slot_record = {
        void apply(inout bit<8> value, out bit<1> result) {
            if (value > 0) {
                value = value - 1;
                result = 1;
            } else {
                result = 0;
            }
        }
    };

    RegisterAction<bit<8>, bit<16>, bit<16>>(slot_write_index_register)
        allocate_slot_record = {
        void apply(inout bit<8> value, out bit<16> result) {
            result = (bit<16>)value;
            if (value == VLLEA_RECORDS_PER_SLOT - 1) {
                value = 0;
            } else {
                value = value + 1;
            }
        }
    };

    RegisterAction<bit<8>, bit<16>, bit<16>>(slot_read_index_register)
        dequeue_slot_record = {
        void apply(inout bit<8> value, out bit<16> result) {
            result = (bit<16>)value;
            if (value == VLLEA_RECORDS_PER_SLOT - 1) {
                value = 0;
            } else {
                value = value + 1;
            }
        }
    };

    RegisterAction<bit<32>, bit<24>, bit<32>>(last_seen_register)
        touch_last_seen = {
        void apply(inout bit<32> value, out bit<32> result) {
            result = value;
            value = value + 1;
        }
    };

    RegisterAction<bit<32>, bit<24>, bit<32>>(token_register)
        update_token_state = {
        void apply(inout bit<32> value, out bit<32> result) {
            /* Consume the exp_lut output.  A fixed +1 update leaves
             * meta.token_increment unused, allowing the compiler to remove
             * exp_lut's 32-bit action data from hardware. */
            value = value + meta.token_increment;
            result = value;
        }
    };

    action drop_packet() {
        meta.drop = 1;
        ig_dprsr_md.drop_ctl = 1;
    }

    action set_link(bit<24> link_id) {
        meta.link_id = link_id;
        meta.link_valid = 1;
    }

    table flow_to_link {
        key = {
            ig_intr_md.ingress_port: exact;
            hdr.ipv4.src_addr: exact;
            hdr.ipv4.dst_addr: exact;
            hdr.ipv4.protocol: exact;
            hdr.udp.src_port: exact;
            hdr.udp.dst_port: exact;
        }
        actions = { set_link; @defaultonly drop_packet; }
        size = VLLEA_LINK_CAPACITY;
        const default_action = drop_packet();
    }

    action set_link_profile(
        bit<1> active,
        bit<16> delay_slots,
        bit<16> rate_operand,
        bit<8> loss_threshold_bucket)
    {
        meta.profile_valid = 1;
        meta.active = active;
        meta.delay_slots = delay_slots;
        meta.rate_operand = rate_operand;
        meta.loss_threshold_bucket = loss_threshold_bucket;
    }

    table link_profile {
        key = { meta.link_id: exact; }
        actions = { set_link_profile; @defaultonly drop_packet; }
        size = VLLEA_LINK_CAPACITY;
        const default_action = drop_packet();
    }

    action mark_loss_from_lut() {
        meta.drop = 1;
    }

    table loss_compare_lut {
        key = {
            meta.loss_bucket: exact;
            meta.loss_threshold_bucket: exact;
        }
        actions = { mark_loss_from_lut; @defaultonly NoAction; }
        size = 65536;
        const default_action = NoAction();
    }

    action set_log_rate(bit<16> logarithm) {
        meta.rate_log = logarithm;
    }

    table log_rate_lut {
        key = { meta.rate_operand: exact; }
        actions = { set_log_rate; @defaultonly NoAction; }
        size = VLLEA_LUT_ENTRIES;
        const default_action = NoAction();
    }

    action set_log_elapsed(bit<16> logarithm) {
        meta.elapsed_log = logarithm;
    }

    table log_elapsed_lut {
        key = { meta.elapsed_operand: exact; }
        actions = { set_log_elapsed; @defaultonly NoAction; }
        size = VLLEA_LUT_ENTRIES;
        const default_action = NoAction();
    }

    action set_exp_result(bit<32> result) {
        meta.token_increment = result;
    }

    table exp_lut {
        key = { meta.exponent_sum: exact; }
        actions = { set_exp_result; @defaultonly NoAction; }
        size = VLLEA_LUT_ENTRIES;
        const default_action = NoAction();
    }

    /* Keep each address operation behind a table boundary so the Tofino
     * compiler may place dependent calculations in distinct MAU stages. */
    action calculate_target_slot() {
        meta.target_slot = meta.front_slot + meta.delay_slots;
    }

    table target_slot_stage {
        actions = { calculate_target_slot; }
        size = 1;
        const default_action = calculate_target_slot();
    }

    action calculate_slot_offset() {
        meta.slot_offset =
            (bit<32>)meta.target_slot << VLLEA_SLOT_STRIDE_SHIFT;
    }

    table slot_offset_stage {
        actions = { calculate_slot_offset; }
        size = 1;
        const default_action = calculate_slot_offset();
    }

    action calculate_record_offset() {
        meta.record_offset =
            (bit<32>)meta.record_index << VLLEA_RECORD_STRIDE_SHIFT;
    }

    table write_record_offset_stage {
        actions = { calculate_record_offset; }
        size = 1;
        const default_action = calculate_record_offset();
    }

    table read_record_offset_stage {
        actions = { calculate_record_offset; }
        size = 1;
        const default_action = calculate_record_offset();
    }

    action save_inner_ethernet() {
        hdr.inner_ethernet = hdr.ethernet;
    }

    table save_inner_stage {
        actions = { save_inner_ethernet; }
        size = 1;
        const default_action = save_inner_ethernet();
    }

    action calculate_timer_slot_offset() {
        meta.slot_offset =
            (bit<32>)meta.target_slot << VLLEA_SLOT_STRIDE_SHIFT;
    }

    table timer_slot_offset_stage {
        actions = { calculate_timer_slot_offset; }
        size = 1;
        const default_action = calculate_timer_slot_offset();
    }

    action set_rdma_write_profile(
        bit<48> server_dst_mac,
        bit<48> server_src_mac,
        bit<128> server_gid,
        bit<24> qpn,
        bit<32> rkey,
        bit<32> address_high,
        bit<32> address_low,
        bit<32> context_link_id,
        bit<32> final_egress_port,
        bit<24> qp_index,
        bit<9> server_port)
    {
        hdr.inner_ethernet.setValid();
        hdr.grh.setValid();
        hdr.bth.setValid();
        hdr.reth.setValid();
        hdr.context.setValid();
        hdr.ethernet.dst_addr = server_dst_mac;
        hdr.ethernet.src_addr = server_src_mac;
        hdr.ethernet.ether_type = ETHERTYPE_ROCE;
        hdr.grh.version = 6;
        hdr.grh.traffic_class = 0;
        hdr.grh.flow_label = 0;
        hdr.grh.payload_length = meta.rdma_payload_length + 28;
        hdr.grh.next_header = 0x1b;
        hdr.grh.hop_limit = 0xff;
        hdr.grh.source_gid = 0;
        hdr.grh.destination_gid = server_gid;
        hdr.bth.opcode = RDMA_WRITE_ONLY;
        hdr.bth.solicited_event = 0;
        hdr.bth.migration_request = 0;
        hdr.bth.pad_count = 0;
        hdr.bth.transport_version = 0;
        hdr.bth.partition_key = 0xffff;
        hdr.bth.reserved0 = 0;
        hdr.bth.destination_qp = qpn;
        hdr.bth.acknowledge_request = 0;
        hdr.bth.reserved1 = 0;
        hdr.bth.packet_sequence_number = 0;
        hdr.reth.virtual_address[63:32] = address_high;
        hdr.reth.virtual_address[31:0] = address_low;
        hdr.reth.remote_key = rkey;
        hdr.reth.dma_length = (bit<32>)meta.rdma_payload_length;
        hdr.context.magic = VLLEA_RECORD_MAGIC;
        hdr.context.version = VLLEA_RECORD_VERSION;
        hdr.context.flags = 0;
        hdr.context.record_length = (bit<32>)meta.rdma_payload_length;
        hdr.context.original_length = (bit<32>)meta.packet_length;
        hdr.context.link_id = context_link_id;
        hdr.context.release_slot = 0;
        hdr.context.record_index = 0;
        hdr.context.release_generation = 0;
        hdr.context.final_egress_port = final_egress_port;
        meta.qp_index = qp_index;
        ig_tm_md.ucast_egress_port = (PortId_t)server_port;
    }

    table rdma_write_profile {
        key = { meta.link_id: exact; }
        actions = { set_rdma_write_profile; @defaultonly drop_packet; }
        size = VLLEA_LINK_CAPACITY;
        const default_action = drop_packet();
    }

    action set_rdma_read_profile(
        bit<48> server_dst_mac,
        bit<48> server_src_mac,
        bit<128> server_gid,
        bit<24> qpn,
        bit<32> rkey,
        bit<32> address_high,
        bit<32> address_low,
        bit<24> qp_index,
        bit<9> server_port)
    {
        hdr.grh.setValid();
        hdr.bth.setValid();
        hdr.reth.setValid();
        hdr.timer.setInvalid();
        hdr.timer_padding.setInvalid();
        hdr.ethernet.dst_addr = server_dst_mac;
        hdr.ethernet.src_addr = server_src_mac;
        hdr.ethernet.ether_type = ETHERTYPE_ROCE;
        hdr.grh.version = 6;
        hdr.grh.traffic_class = 0;
        hdr.grh.flow_label = 0;
        hdr.grh.payload_length = 28;
        hdr.grh.next_header = 0x1b;
        hdr.grh.hop_limit = 0xff;
        hdr.grh.source_gid = 0;
        hdr.grh.destination_gid = server_gid;
        hdr.bth.opcode = RDMA_READ_REQUEST;
        hdr.bth.solicited_event = 0;
        hdr.bth.migration_request = 0;
        hdr.bth.pad_count = 0;
        hdr.bth.transport_version = 0;
        hdr.bth.partition_key = 0xffff;
        hdr.bth.reserved0 = 0;
        hdr.bth.destination_qp = qpn;
        hdr.bth.acknowledge_request = 1;
        hdr.bth.reserved1 = 0;
        hdr.bth.packet_sequence_number = 0;
        hdr.reth.virtual_address[63:32] = address_high;
        hdr.reth.virtual_address[31:0] = address_low;
        hdr.reth.remote_key = rkey;
        hdr.reth.dma_length = 2048;
        meta.qp_index = qp_index;
        ig_tm_md.ucast_egress_port = (PortId_t)server_port;
    }

    table timer_read_profile {
        key = { ig_intr_md.ingress_port: exact; }
        actions = { set_rdma_read_profile; @defaultonly drop_packet; }
        size = 1;
        const default_action = drop_packet();
    }

    action add_write_slot_offset() {
        hdr.reth.virtual_address[31:0] =
            hdr.reth.virtual_address[31:0] + meta.slot_offset;
    }

    table write_address_stage {
        actions = { add_write_slot_offset; }
        size = 1;
        const default_action = add_write_slot_offset();
    }

    action add_read_slot_offset() {
        hdr.reth.virtual_address[31:0] =
            hdr.reth.virtual_address[31:0] + meta.slot_offset;
    }

    table read_address_stage {
        actions = { add_read_slot_offset; }
        size = 1;
        const default_action = add_read_slot_offset();
    }

    action add_record_offset() {
        hdr.reth.virtual_address[31:0] =
            hdr.reth.virtual_address[31:0] + meta.record_offset;
    }

    table write_record_address_stage {
        actions = { add_record_offset; }
        size = 1;
        const default_action = add_record_offset();
    }

    table read_record_address_stage {
        actions = { add_record_offset; }
        size = 1;
        const default_action = add_record_offset();
    }

    action set_write_dynamic_fields() {
        hdr.bth.packet_sequence_number = meta.psn;
        hdr.context.release_slot = (bit<32>)meta.target_slot;
        hdr.context.record_index = (bit<32>)meta.record_index;
    }

    table write_dynamic_stage {
        actions = { set_write_dynamic_fields; }
        size = 1;
        const default_action = set_write_dynamic_fields();
    }

    action set_write_flags() {
        hdr.context.flags = (bit<8>)meta.drop;
    }

    table write_flags_stage {
        actions = { set_write_flags; }
        size = 1;
        const default_action = set_write_flags();
    }

    action set_read_dynamic_fields() {
        hdr.bth.packet_sequence_number = meta.psn;
    }

    table read_dynamic_stage {
        actions = { set_read_dynamic_fields; }
        size = 1;
        const default_action = set_read_dynamic_fields();
    }

    action normalize_link_shim() {
        hdr.ethernet = hdr.inner_ethernet;
    }

    table normalize_link_shim_stage {
        actions = { normalize_link_shim; }
        size = 1;
        const default_action = normalize_link_shim();
    }

    action invalidate_link_shim() {
        hdr.link_shim.setInvalid();
        hdr.inner_ethernet.setInvalid();
    }

    table invalidate_link_shim_stage {
        actions = { invalidate_link_shim; }
        size = 1;
        const default_action = invalidate_link_shim();
    }

    action copy_released_packet() {
        ig_tm_md.ucast_egress_port = (PortId_t)hdr.context.final_egress_port;
        hdr.ethernet = hdr.inner_ethernet;
    }

    table release_copy_stage {
        actions = { copy_released_packet; }
        size = 1;
        const default_action = copy_released_packet();
    }

    action strip_rdma_headers() {
        hdr.inner_ethernet.setInvalid();
        hdr.grh.setInvalid();
        hdr.bth.setInvalid();
        hdr.reth.setInvalid();
        hdr.aeth.setInvalid();
        hdr.context.setInvalid();
    }

    table release_strip_stage {
        actions = { strip_rdma_headers; }
        size = 1;
        const default_action = strip_rdma_headers();
    }

    action mark_emulated_drop() {
        meta.drop = 1;
    }

    apply {
        meta.link_valid = 0;
        meta.profile_valid = 0;
        meta.active = 0;
        meta.drop = 0;
        meta.rate_log = 0;
        meta.elapsed_log = 0;
        meta.token_increment = 0;
        meta.packet_length = 0;
        ig_tm_md.bypass_egress = 1;

        if (hdr.ipv4.isValid()) {
            /* The reference profile accepts untagged IPv4 frames only. */
            meta.packet_length = hdr.ipv4.total_len + 14;
        }

        if (ig_intr_md.ingress_port == VLLEA_PCIE_RECIRC_PORT) {
            ig_tm_md.ucast_egress_port = (PortId_t)VLLEA_PCIE_CPU_PORT;
        } else if (hdr.aeth.isValid()) {
            meta.return_valid = 1;
            if (!hdr.context.isValid()) {
                meta.return_valid = 0;
            }
            if (!hdr.inner_ethernet.isValid()) {
                meta.return_valid = 0;
            }
            if (hdr.bth.opcode != RDMA_READ_RESPONSE_ONLY) {
                meta.return_valid = 0;
            }
            if (ig_intr_md.ingress_port != VLLEA_RDMA_RETURN_PORT) {
                meta.return_valid = 0;
            }
            if (hdr.context.magic != VLLEA_RECORD_MAGIC) {
                meta.return_valid = 0;
            }
            if (hdr.context.version != VLLEA_RECORD_VERSION) {
                meta.return_valid = 0;
            }
            if (hdr.context.final_egress_port >= 512) {
                meta.return_valid = 0;
            }
            if (meta.return_valid == 1 && hdr.context.flags == 0) {
                release_copy_stage.apply();
            } else {
                drop_packet();
            }
            release_strip_stage.apply();
        } else if (hdr.reth.isValid() || hdr.aeth.isValid()) {
            /* Only an RDMA READ response may re-enter the forwarding path. */
            drop_packet();
        } else if (hdr.timer.isValid()) {
            if (hdr.timer.command == TIMER_ADVANCE_AND_READ) {
                meta.front_slot = advance_front_slot.execute(0);
                advance_slot_boundary.execute(0);
            } else if (hdr.timer.command == TIMER_READ_CURRENT) {
                meta.front_slot = read_front_slot.execute(0);
            } else {
                drop_packet();
            }
            meta.target_slot = meta.front_slot;
            meta.queue_has_record =
                consume_slot_record.execute(meta.front_slot);
            if (meta.queue_has_record == 1) {
                meta.record_index =
                    dequeue_slot_record.execute(meta.front_slot);
            }
            timer_slot_offset_stage.apply();
            read_record_offset_stage.apply();
            if (meta.queue_has_record == 1) {
                timer_read_profile.apply();
                meta.psn = (bit<24>)allocate_psn.execute(meta.qp_index);
                read_address_stage.apply();
                read_record_address_stage.apply();
                read_dynamic_stage.apply();
            } else {
                drop_packet();
            }
        } else if (hdr.ipv4.isValid()) {
            if (hdr.link_shim.isValid()) {
                meta.link_id = hdr.link_shim.link_id;
                meta.link_valid = 1;
                normalize_link_shim_stage.apply();
                invalidate_link_shim_stage.apply();
            } else {
                flow_to_link.apply();
            }

            if (meta.drop == 0 && meta.link_valid == 1) {
                link_profile.apply();
            }
            if (meta.drop == 0 && meta.profile_valid == 1 && meta.active == 1) {
                meta.front_slot = read_front_slot.execute(0);
                target_slot_stage.apply();
                slot_offset_stage.apply();
                meta.queue_has_space =
                    reserve_slot_record.execute(meta.target_slot);
                if (meta.queue_has_space == 1) {
                    meta.record_index =
                        allocate_slot_record.execute(meta.target_slot);
                }
                write_record_offset_stage.apply();

                meta.elapsed_operand = (bit<16>)ig_prsr_md.global_tstamp;
                log_rate_lut.apply();
                log_elapsed_lut.apply();
                meta.exponent_sum = meta.rate_log + meta.elapsed_log;
                exp_lut.apply();
                touch_last_seen.execute(meta.link_id);
                update_token_state.execute(meta.link_id);

                meta.meter_color = (bit<2>)rate_meter.execute(meta.link_id);
                meta.random_value = loss_rng.get();
                meta.loss_bucket = meta.random_value[31:24];
                if (meta.meter_color == 2) {
                    mark_emulated_drop();
                }
                loss_compare_lut.apply();
                if (meta.queue_has_space == 1) {
                    save_inner_stage.apply();
                    meta.rdma_payload_length = meta.packet_length + 32;
                    rdma_write_profile.apply();
                    meta.psn = (bit<24>)allocate_psn.execute(meta.qp_index);
                    write_address_stage.apply();
                    write_record_address_stage.apply();
                    write_dynamic_stage.apply();
                    write_flags_stage.apply();
                } else {
                    drop_packet();
                }
            } else if (meta.drop == 0) {
                drop_packet();
            }
        } else {
            drop_packet();
        }
    }
}

control SwitchIngressDeparser(
    packet_out packet,
    inout headers_t hdr,
    in metadata_t meta,
    in ingress_intrinsic_metadata_for_deparser_t ig_dprsr_md)
{
    apply {
        packet.emit(hdr.ethernet);
        packet.emit(hdr.grh);
        packet.emit(hdr.bth);
        packet.emit(hdr.reth);
        packet.emit(hdr.aeth);
        packet.emit(hdr.context);
        packet.emit(hdr.inner_ethernet);
        packet.emit(hdr.link_shim);
        packet.emit(hdr.timer);
        packet.emit(hdr.timer_padding);
        packet.emit(hdr.ipv4);
        packet.emit(hdr.udp);
    }
}

Pipeline(
    SwitchIngressParser(),
    SwitchIngress(),
    SwitchIngressDeparser(),
    EmptyEgressParser(),
    EmptyEgress(),
    EmptyEgressDeparser()) pipe;

Switch(pipe) main;

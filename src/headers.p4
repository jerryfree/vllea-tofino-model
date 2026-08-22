#ifndef VLLEA_V1_REFERENCE_HEADERS_P4
#define VLLEA_V1_REFERENCE_HEADERS_P4

const bit<16> ETHERTYPE_IPV4 = 0x0800;
const bit<16> ETHERTYPE_ROCE = 0x8915;
const bit<16> ETHERTYPE_TIMER = 0x88b5;
const bit<16> ETHERTYPE_LINK_SHIM = 0x88b6;

const bit<8> IP_PROTOCOL_UDP = 17;
const bit<8> RDMA_WRITE_ONLY = 0x0a;
const bit<8> RDMA_READ_REQUEST = 0x0c;
const bit<8> RDMA_READ_RESPONSE_ONLY = 0x10;
const bit<8> RDMA_ACKNOWLEDGE = 0x11;
const bit<8> TIMER_ADVANCE_AND_READ = 1;
const bit<8> TIMER_READ_CURRENT = 2;

const bit<16> VLLEA_RECORD_MAGIC = 0x564c;
const bit<8> VLLEA_RECORD_VERSION = 1;

header ethernet_t {
    bit<48> dst_addr;
    bit<48> src_addr;
    bit<16> ether_type;
}

/* Optional experiment shim. Production classification can instead use the
 * flow_to_link table; the shim makes a LinkID explicit in packet tests. */
header link_shim_t {
    bit<24> link_id;
    bit<8> flags;
    bit<16> inner_ether_type;
}

header timer_t {
    bit<16> magic;
    bit<8> command;
    bit<8> reserved;
}

/* Minimum-size Ethernet padding carried by the 18-byte timer trigger. */
header timer_padding_t {
    bit<336> bytes;
}

header ipv4_t {
    bit<4> version;
    bit<4> ihl;
    bit<8> diffserv;
    bit<16> total_len;
    bit<16> identification;
    bit<3> flags;
    bit<13> frag_offset;
    bit<8> ttl;
    bit<8> protocol;
    bit<16> hdr_checksum;
    bit<32> src_addr;
    bit<32> dst_addr;
}

header udp_t {
    bit<16> src_port;
    bit<16> dst_port;
    bit<16> length;
    bit<16> checksum;
}

/* RoCEv1 transport headers used by the external-memory offload path. */
header grh_t {
    bit<4> version;
    bit<8> traffic_class;
    bit<20> flow_label;
    bit<16> payload_length;
    bit<8> next_header;
    bit<8> hop_limit;
    bit<128> source_gid;
    bit<128> destination_gid;
}

header bth_t {
    bit<8> opcode;
    bit<1> solicited_event;
    bit<1> migration_request;
    bit<2> pad_count;
    bit<4> transport_version;
    bit<16> partition_key;
    bit<8> reserved0;
    bit<24> destination_qp;
    bit<1> acknowledge_request;
    bit<7> reserved1;
    bit<24> packet_sequence_number;
}

header reth_t {
    bit<64> virtual_address;
    bit<32> remote_key;
    bit<32> dma_length;
}

/* ACK Extended Transport Header carried by ACK and RDMA READ responses. */
header aeth_t {
    bit<8> syndrome;
    bit<24> message_sequence_number;
}

/*
 * Versioned record stored in remote memory before the original frame.
 * record_length is the exact RDMA payload length (this header plus the
 * original Ethernet frame), not the reserved per-record stride.
 */
header emulation_context_t {
    bit<16> magic;
    bit<8> version;
    bit<8> flags;
    bit<32> record_length;
    bit<32> original_length;
    bit<32> link_id;
    bit<32> release_slot;
    bit<32> record_index;
    bit<32> release_generation;
    bit<32> final_egress_port;
}

struct headers_t {
    ethernet_t ethernet;
    grh_t grh;
    bth_t bth;
    reth_t reth;
    aeth_t aeth;
    emulation_context_t context;
    ethernet_t inner_ethernet;
    link_shim_t link_shim;
    timer_t timer;
    timer_padding_t timer_padding;
    ipv4_t ipv4;
    udp_t udp;
}

struct metadata_t {
    bit<24> link_id;
    bit<1> link_valid;
    bit<1> profile_valid;
    bit<1> active;
    bit<1> drop;
    bit<16> delay_slots;
    bit<16> front_slot;
    bit<16> target_slot;
    bit<16> rate_operand;
    bit<16> elapsed_operand;
    bit<16> rate_log;
    bit<16> elapsed_log;
    bit<16> exponent_sum;
    bit<32> token_increment;
    bit<32> random_value;
    bit<8> loss_bucket;
    bit<8> loss_threshold_bucket;
    bit<2> meter_color;
    bit<32> slot_offset;
    bit<32> record_offset;
    bit<16> record_index;
    bit<1> queue_has_space;
    bit<1> queue_has_record;
    bit<1> return_valid;
    bit<16> packet_length;
    bit<16> rdma_payload_length;
    bit<24> qp_index;
    bit<24> psn;
}

struct empty_header_t {}
struct empty_metadata_t {}

#endif

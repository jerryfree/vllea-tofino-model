#define _POSIX_C_SOURCE 200809L

#include <arpa/inet.h>
#include <errno.h>
#include <infiniband/verbs.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define REGION_BYTES 4096U
#define TEST_BYTES 256U
#define CQ_TIMEOUT_MS 5000L

struct options {
    const char *client_device;
    const char *server_device;
    uint8_t client_port;
    uint8_t server_port;
    int client_gid_index;
    int server_gid_index;
    int strict_negative_status;
};

struct endpoint {
    const char *role;
    const char *device_name;
    struct ibv_context *context;
    struct ibv_pd *pd;
    struct ibv_mr *mr;
    uint8_t *buffer;
    size_t buffer_size;
    uint8_t port_num;
    int gid_index;
    union ibv_gid gid;
    struct ibv_port_attr port_attr;
};

struct qp_pair {
    struct ibv_cq *client_cq;
    struct ibv_cq *server_cq;
    struct ibv_qp *client_qp;
    struct ibv_qp *server_qp;
    uint32_t client_psn;
    uint32_t server_psn;
};

static void usage(FILE *stream, const char *program)
{
    fprintf(stream,
            "Usage: %s --client-dev DEV --server-dev DEV [options]\n"
            "\n"
            "Run real libibverbs RC one-sided functional tests between two\n"
            "RDMA devices (normally two RXE devices on a veth pair).\n"
            "\n"
            "Options:\n"
            "  --client-dev DEV             requester RDMA device (required)\n"
            "  --server-dev DEV             memory-side RDMA device (required)\n"
            "  --client-port N              requester IB port (default: 1)\n"
            "  --server-port N              memory-side IB port (default: 1)\n"
            "  --client-gid-index N         requester source GID (default: auto)\n"
            "  --server-gid-index N         memory-side source GID (default: auto)\n"
            "  --strict-negative-status     require IBV_WC_REM_ACCESS_ERR\n"
            "  --help                       show this help\n",
            program);
}

static int parse_long(const char *text, long minimum, long maximum, long *value)
{
    char *end = NULL;
    long parsed;

    errno = 0;
    parsed = strtol(text, &end, 10);
    if (errno != 0 || end == text || *end != '\0' || parsed < minimum ||
        parsed > maximum) {
        return -1;
    }
    *value = parsed;
    return 0;
}

static int parse_options(int argc, char **argv, struct options *options)
{
    int index;

    memset(options, 0, sizeof(*options));
    options->client_port = 1;
    options->server_port = 1;
    options->client_gid_index = -1;
    options->server_gid_index = -1;

    for (index = 1; index < argc; ++index) {
        const char *argument = argv[index];
        long value;

        if (strcmp(argument, "--help") == 0) {
            usage(stdout, argv[0]);
            return 1;
        }
        if (strcmp(argument, "--strict-negative-status") == 0) {
            options->strict_negative_status = 1;
            continue;
        }
        if (index + 1 >= argc) {
            fprintf(stderr, "missing value after %s\n", argument);
            return -1;
        }
        if (strcmp(argument, "--client-dev") == 0) {
            options->client_device = argv[++index];
        } else if (strcmp(argument, "--server-dev") == 0) {
            options->server_device = argv[++index];
        } else if (strcmp(argument, "--client-port") == 0) {
            if (parse_long(argv[++index], 1, UINT8_MAX, &value) != 0) {
                fprintf(stderr, "invalid client port\n");
                return -1;
            }
            options->client_port = (uint8_t)value;
        } else if (strcmp(argument, "--server-port") == 0) {
            if (parse_long(argv[++index], 1, UINT8_MAX, &value) != 0) {
                fprintf(stderr, "invalid server port\n");
                return -1;
            }
            options->server_port = (uint8_t)value;
        } else if (strcmp(argument, "--client-gid-index") == 0) {
            if (parse_long(argv[++index], 0, INT32_MAX, &value) != 0) {
                fprintf(stderr, "invalid client GID index\n");
                return -1;
            }
            options->client_gid_index = (int)value;
        } else if (strcmp(argument, "--server-gid-index") == 0) {
            if (parse_long(argv[++index], 0, INT32_MAX, &value) != 0) {
                fprintf(stderr, "invalid server GID index\n");
                return -1;
            }
            options->server_gid_index = (int)value;
        } else {
            fprintf(stderr, "unknown option: %s\n", argument);
            return -1;
        }
    }

    if (options->client_device == NULL || options->server_device == NULL) {
        fprintf(stderr, "--client-dev and --server-dev are required\n");
        return -1;
    }
    return 0;
}

static int gid_is_zero(const union ibv_gid *gid)
{
    static const uint8_t zero[16] = {0};

    return memcmp(gid->raw, zero, sizeof(zero)) == 0;
}

static int gid_is_ipv4_mapped(const union ibv_gid *gid)
{
    static const uint8_t prefix[12] = {
        0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0xff, 0xff
    };

    return memcmp(gid->raw, prefix, sizeof(prefix)) == 0;
}

static int select_gid(struct endpoint *endpoint, int requested_index)
{
    int index;
    int selected = -1;
    union ibv_gid candidate;

    if (requested_index >= 0) {
        if (requested_index >= endpoint->port_attr.gid_tbl_len) {
            fprintf(stderr, "%s: GID index %d exceeds table length %d\n",
                    endpoint->role, requested_index,
                    endpoint->port_attr.gid_tbl_len);
            return -1;
        }
        if (ibv_query_gid(endpoint->context, endpoint->port_num,
                          requested_index, &candidate) != 0 ||
            gid_is_zero(&candidate)) {
            fprintf(stderr, "%s: requested GID index %d is unavailable\n",
                    endpoint->role, requested_index);
            return -1;
        }
        endpoint->gid_index = requested_index;
        endpoint->gid = candidate;
        return 0;
    }

    for (index = 0; index < endpoint->port_attr.gid_tbl_len; ++index) {
        if (ibv_query_gid(endpoint->context, endpoint->port_num, index,
                          &candidate) != 0 || gid_is_zero(&candidate)) {
            continue;
        }
        if (selected < 0) {
            selected = index;
            endpoint->gid = candidate;
        }
        if (gid_is_ipv4_mapped(&candidate)) {
            selected = index;
            endpoint->gid = candidate;
            break;
        }
    }
    if (selected < 0) {
        fprintf(stderr, "%s: no usable GID on %s port %u\n",
                endpoint->role, endpoint->device_name, endpoint->port_num);
        return -1;
    }
    endpoint->gid_index = selected;
    return 0;
}

static struct ibv_context *open_device(const char *name)
{
    struct ibv_device **devices;
    struct ibv_context *context = NULL;
    int count = 0;
    int index;

    devices = ibv_get_device_list(&count);
    if (devices == NULL) {
        fprintf(stderr, "ibv_get_device_list failed: %s\n", strerror(errno));
        return NULL;
    }
    for (index = 0; index < count; ++index) {
        if (strcmp(ibv_get_device_name(devices[index]), name) == 0) {
            context = ibv_open_device(devices[index]);
            break;
        }
    }
    if (context == NULL) {
        fprintf(stderr, "cannot open RDMA device '%s'", name);
        if (index < count) {
            fprintf(stderr, ": %s", strerror(errno));
        } else {
            fprintf(stderr, ": device not found");
        }
        fputc('\n', stderr);
    }
    ibv_free_device_list(devices);
    return context;
}

static void endpoint_cleanup(struct endpoint *endpoint)
{
    if (endpoint->mr != NULL) {
        ibv_dereg_mr(endpoint->mr);
    }
    if (endpoint->pd != NULL) {
        ibv_dealloc_pd(endpoint->pd);
    }
    if (endpoint->context != NULL) {
        ibv_close_device(endpoint->context);
    }
    free(endpoint->buffer);
    memset(endpoint, 0, sizeof(*endpoint));
}

static int endpoint_init(struct endpoint *endpoint, const char *role,
                         const char *device_name, uint8_t port_num,
                         int requested_gid_index, int access)
{
    char gid_text[INET6_ADDRSTRLEN];

    memset(endpoint, 0, sizeof(*endpoint));
    endpoint->role = role;
    endpoint->device_name = device_name;
    endpoint->port_num = port_num;
    endpoint->buffer_size = REGION_BYTES;

    endpoint->context = open_device(device_name);
    if (endpoint->context == NULL) {
        goto fail;
    }
    if (ibv_query_port(endpoint->context, endpoint->port_num,
                       &endpoint->port_attr) != 0) {
        fprintf(stderr, "%s: ibv_query_port failed: %s\n", role,
                strerror(errno));
        goto fail;
    }
    if (endpoint->port_attr.state != IBV_PORT_ACTIVE) {
        fprintf(stderr, "%s: %s port %u is not ACTIVE (state %u)\n", role,
                device_name, port_num, endpoint->port_attr.state);
        goto fail;
    }
    if (select_gid(endpoint, requested_gid_index) != 0) {
        goto fail;
    }
    endpoint->pd = ibv_alloc_pd(endpoint->context);
    if (endpoint->pd == NULL) {
        fprintf(stderr, "%s: ibv_alloc_pd failed: %s\n", role,
                strerror(errno));
        goto fail;
    }
    if (posix_memalign((void **)&endpoint->buffer, 4096,
                       endpoint->buffer_size) != 0) {
        fprintf(stderr, "%s: cannot allocate registered buffer\n", role);
        goto fail;
    }
    memset(endpoint->buffer, 0, endpoint->buffer_size);
    endpoint->mr = ibv_reg_mr(endpoint->pd, endpoint->buffer,
                              endpoint->buffer_size, access);
    if (endpoint->mr == NULL) {
        fprintf(stderr, "%s: ibv_reg_mr failed: %s\n", role,
                strerror(errno));
        goto fail;
    }

    if (inet_ntop(AF_INET6, endpoint->gid.raw, gid_text,
                  sizeof(gid_text)) == NULL) {
        strcpy(gid_text, "<unprintable>");
    }
    printf("# INFO %-6s dev=%s port=%u gid_index=%d gid=%s pd=%p cq=pending "
           "mr=%p addr=0x%" PRIxPTR " length=%zu lkey=0x%08x rkey=0x%08x\n",
           endpoint->role, endpoint->device_name, endpoint->port_num,
           endpoint->gid_index, gid_text, (void *)endpoint->pd,
           (void *)endpoint->mr, (uintptr_t)endpoint->buffer,
           endpoint->buffer_size, endpoint->mr->lkey, endpoint->mr->rkey);
    return 0;

fail:
    endpoint_cleanup(endpoint);
    return -1;
}

static void qp_pair_cleanup(struct qp_pair *pair)
{
    if (pair->client_qp != NULL) {
        ibv_destroy_qp(pair->client_qp);
    }
    if (pair->server_qp != NULL) {
        ibv_destroy_qp(pair->server_qp);
    }
    if (pair->client_cq != NULL) {
        ibv_destroy_cq(pair->client_cq);
    }
    if (pair->server_cq != NULL) {
        ibv_destroy_cq(pair->server_cq);
    }
    memset(pair, 0, sizeof(*pair));
}

static struct ibv_qp *create_rc_qp(struct ibv_pd *pd, struct ibv_cq *cq)
{
    struct ibv_qp_init_attr init_attr;

    memset(&init_attr, 0, sizeof(init_attr));
    init_attr.send_cq = cq;
    init_attr.recv_cq = cq;
    init_attr.qp_type = IBV_QPT_RC;
    init_attr.cap.max_send_wr = 16;
    init_attr.cap.max_recv_wr = 1;
    init_attr.cap.max_send_sge = 1;
    init_attr.cap.max_recv_sge = 1;
    init_attr.sq_sig_all = 0;
    return ibv_create_qp(pd, &init_attr);
}

static int qp_to_init(struct ibv_qp *qp, uint8_t port_num)
{
    struct ibv_qp_attr attr;
    int mask = IBV_QP_STATE | IBV_QP_PKEY_INDEX | IBV_QP_PORT |
               IBV_QP_ACCESS_FLAGS;

    memset(&attr, 0, sizeof(attr));
    attr.qp_state = IBV_QPS_INIT;
    attr.pkey_index = 0;
    attr.port_num = port_num;
    attr.qp_access_flags = IBV_ACCESS_REMOTE_READ | IBV_ACCESS_REMOTE_WRITE;
    return ibv_modify_qp(qp, &attr, mask);
}

static enum ibv_mtu minimum_mtu(enum ibv_mtu left, enum ibv_mtu right)
{
    return left < right ? left : right;
}

static int qp_to_rtr(struct ibv_qp *qp, const struct endpoint *local,
                     const struct endpoint *remote, uint32_t remote_qpn,
                     uint32_t remote_psn)
{
    struct ibv_qp_attr attr;
    int mask = IBV_QP_STATE | IBV_QP_AV | IBV_QP_PATH_MTU |
               IBV_QP_DEST_QPN | IBV_QP_RQ_PSN |
               IBV_QP_MAX_DEST_RD_ATOMIC | IBV_QP_MIN_RNR_TIMER;

    memset(&attr, 0, sizeof(attr));
    attr.qp_state = IBV_QPS_RTR;
    attr.path_mtu = minimum_mtu(local->port_attr.active_mtu,
                                remote->port_attr.active_mtu);
    attr.dest_qp_num = remote_qpn;
    attr.rq_psn = remote_psn;
    attr.max_dest_rd_atomic = 4;
    attr.min_rnr_timer = 12;
    attr.ah_attr.is_global = 1;
    attr.ah_attr.port_num = local->port_num;
    attr.ah_attr.grh.dgid = remote->gid;
    attr.ah_attr.grh.sgid_index = local->gid_index;
    attr.ah_attr.grh.hop_limit = 64;
    return ibv_modify_qp(qp, &attr, mask);
}

static int qp_to_rts(struct ibv_qp *qp, uint32_t local_psn)
{
    struct ibv_qp_attr attr;
    int mask = IBV_QP_STATE | IBV_QP_TIMEOUT | IBV_QP_RETRY_CNT |
               IBV_QP_RNR_RETRY | IBV_QP_SQ_PSN | IBV_QP_MAX_QP_RD_ATOMIC;

    memset(&attr, 0, sizeof(attr));
    attr.qp_state = IBV_QPS_RTS;
    attr.timeout = 14;
    attr.retry_cnt = 7;
    attr.rnr_retry = 7;
    attr.sq_psn = local_psn;
    attr.max_rd_atomic = 4;
    return ibv_modify_qp(qp, &attr, mask);
}

static int qp_pair_init(struct qp_pair *pair, const struct endpoint *client,
                        const struct endpoint *server, unsigned int sequence)
{
    memset(pair, 0, sizeof(*pair));
    pair->client_psn = (0x123400U + sequence * 0x101U) & 0xffffffU;
    pair->server_psn = (0x567800U + sequence * 0x101U) & 0xffffffU;

    pair->client_cq = ibv_create_cq(client->context, 16, NULL, NULL, 0);
    pair->server_cq = ibv_create_cq(server->context, 16, NULL, NULL, 0);
    if (pair->client_cq == NULL || pair->server_cq == NULL) {
        fprintf(stderr, "ibv_create_cq failed: %s\n", strerror(errno));
        goto fail;
    }
    pair->client_qp = create_rc_qp(client->pd, pair->client_cq);
    pair->server_qp = create_rc_qp(server->pd, pair->server_cq);
    if (pair->client_qp == NULL || pair->server_qp == NULL) {
        fprintf(stderr, "ibv_create_qp failed: %s\n", strerror(errno));
        goto fail;
    }
    if (qp_to_init(pair->client_qp, client->port_num) != 0 ||
        qp_to_init(pair->server_qp, server->port_num) != 0) {
        fprintf(stderr, "RC QP INIT transition failed: %s\n", strerror(errno));
        goto fail;
    }
    if (qp_to_rtr(pair->client_qp, client, server,
                  pair->server_qp->qp_num, pair->server_psn) != 0 ||
        qp_to_rtr(pair->server_qp, server, client,
                  pair->client_qp->qp_num, pair->client_psn) != 0) {
        fprintf(stderr, "RC QP RTR transition failed: %s\n", strerror(errno));
        goto fail;
    }
    if (qp_to_rts(pair->client_qp, pair->client_psn) != 0 ||
        qp_to_rts(pair->server_qp, pair->server_psn) != 0) {
        fprintf(stderr, "RC QP RTS transition failed: %s\n", strerror(errno));
        goto fail;
    }

    printf("# INFO qp_pair=%u client_qpn=0x%06x server_qpn=0x%06x "
           "client_cq=%p server_cq=%p state=RTS\n",
           sequence, pair->client_qp->qp_num, pair->server_qp->qp_num,
           (void *)pair->client_cq, (void *)pair->server_cq);
    return 0;

fail:
    qp_pair_cleanup(pair);
    return -1;
}

static int post_one_sided(struct ibv_qp *qp, struct ibv_mr *local_mr,
                          enum ibv_wr_opcode opcode, size_t local_offset,
                          size_t length, uint64_t remote_address,
                          uint32_t remote_key, uint64_t work_request_id)
{
    struct ibv_sge sge;
    struct ibv_send_wr wr;
    struct ibv_send_wr *bad_wr = NULL;

    memset(&sge, 0, sizeof(sge));
    sge.addr = (uintptr_t)((uint8_t *)local_mr->addr + local_offset);
    sge.length = (uint32_t)length;
    sge.lkey = local_mr->lkey;

    memset(&wr, 0, sizeof(wr));
    wr.wr_id = work_request_id;
    wr.sg_list = &sge;
    wr.num_sge = 1;
    wr.opcode = opcode;
    wr.send_flags = IBV_SEND_SIGNALED;
    wr.wr.rdma.remote_addr = remote_address;
    wr.wr.rdma.rkey = remote_key;
    return ibv_post_send(qp, &wr, &bad_wr);
}

static long elapsed_ms(const struct timespec *start,
                       const struct timespec *now)
{
    return (now->tv_sec - start->tv_sec) * 1000L +
           (now->tv_nsec - start->tv_nsec) / 1000000L;
}

static int wait_for_completion(struct ibv_cq *cq, uint64_t expected_id,
                               struct ibv_wc *completion)
{
    struct timespec start;
    struct timespec now;
    struct timespec pause = {.tv_sec = 0, .tv_nsec = 1000000L};
    int polled;

    if (clock_gettime(CLOCK_MONOTONIC, &start) != 0) {
        return -1;
    }
    for (;;) {
        polled = ibv_poll_cq(cq, 1, completion);
        if (polled < 0) {
            fprintf(stderr, "ibv_poll_cq failed\n");
            return -1;
        }
        if (polled == 1) {
            if (completion->wr_id != expected_id) {
                fprintf(stderr, "unexpected work request id: got 0x%" PRIx64
                        ", expected 0x%" PRIx64 "\n",
                        completion->wr_id, expected_id);
                return -1;
            }
            return 0;
        }
        if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
            return -1;
        }
        if (elapsed_ms(&start, &now) >= CQ_TIMEOUT_MS) {
            fprintf(stderr, "completion timed out after %ld ms\n",
                    CQ_TIMEOUT_MS);
            return -1;
        }
        nanosleep(&pause, NULL);
    }
}

static void fill_pattern(uint8_t *buffer, size_t length, uint8_t seed)
{
    size_t index;

    for (index = 0; index < length; ++index) {
        buffer[index] = (uint8_t)(seed + index * 29U + (index >> 2));
    }
}

static int require_success(const char *name, const struct ibv_wc *completion)
{
    if (completion->status != IBV_WC_SUCCESS) {
        printf("not ok - %s: completion=%s (%d) vendor_err=0x%x\n", name,
               ibv_wc_status_str(completion->status), completion->status,
               completion->vendor_err);
        return -1;
    }
    return 0;
}

static int run_positive_tests(struct endpoint *client,
                              struct endpoint *server)
{
    struct qp_pair pair;
    struct ibv_wc completion;
    const uint64_t write_id = UINT64_C(0x1001);
    const uint64_t read_id = UINT64_C(0x1002);
    int result = -1;

    if (qp_pair_init(&pair, client, server, 1) != 0) {
        return -1;
    }

    fill_pattern(client->buffer, TEST_BYTES, 0x31);
    memset(server->buffer, 0, TEST_BYTES);
    if (post_one_sided(pair.client_qp, client->mr, IBV_WR_RDMA_WRITE,
                       0, TEST_BYTES, (uintptr_t)server->buffer,
                       server->mr->rkey, write_id) != 0 ||
        wait_for_completion(pair.client_cq, write_id, &completion) != 0 ||
        require_success("RDMA WRITE completion", &completion) != 0) {
        goto out;
    }
    __sync_synchronize();
    if (memcmp(client->buffer, server->buffer, TEST_BYTES) != 0) {
        printf("not ok - RDMA WRITE: remote MR payload mismatch\n");
        goto out;
    }
    printf("ok 1 - RDMA WRITE changed the registered remote MR\n");

    fill_pattern(server->buffer, TEST_BYTES, 0xa7);
    memset(client->buffer, 0, TEST_BYTES);
    __sync_synchronize();
    if (post_one_sided(pair.client_qp, client->mr, IBV_WR_RDMA_READ,
                       0, TEST_BYTES, (uintptr_t)server->buffer,
                       server->mr->rkey, read_id) != 0 ||
        wait_for_completion(pair.client_cq, read_id, &completion) != 0 ||
        require_success("RDMA READ completion", &completion) != 0) {
        goto out;
    }
    if (memcmp(client->buffer, server->buffer, TEST_BYTES) != 0) {
        printf("not ok - RDMA READ: local MR payload mismatch\n");
        goto out;
    }
    printf("ok 2 - RDMA READ copied the registered remote MR locally\n");
    result = 0;

out:
    qp_pair_cleanup(&pair);
    return result;
}

static int run_negative_test(const char *name, unsigned int sequence,
                             uint64_t remote_address, uint32_t remote_key,
                             struct endpoint *client,
                             struct endpoint *server, int strict_status)
{
    struct qp_pair pair;
    struct ibv_wc completion;
    uint8_t server_before[REGION_BYTES];
    uint64_t work_request_id = UINT64_C(0x2000) + sequence;
    int post_result;
    int result = -1;

    if (qp_pair_init(&pair, client, server, sequence) != 0) {
        return -1;
    }
    fill_pattern(client->buffer, TEST_BYTES, (uint8_t)(0x50U + sequence));
    fill_pattern(server->buffer, server->buffer_size,
                 (uint8_t)(0xc0U + sequence));
    memcpy(server_before, server->buffer, server->buffer_size);
    __sync_synchronize();
    post_result = post_one_sided(pair.client_qp, client->mr,
                                 IBV_WR_RDMA_WRITE, 0, TEST_BYTES,
                                 remote_address, remote_key,
                                 work_request_id);
    if (post_result != 0) {
        printf("ok %u - %s rejected synchronously by ibv_post_send: %s\n",
               sequence + 1, name, strerror(post_result));
        result = 0;
        goto out;
    }
    if (wait_for_completion(pair.client_cq, work_request_id, &completion) != 0) {
        printf("not ok - %s: no error completion\n", name);
        goto out;
    }
    if (completion.status == IBV_WC_SUCCESS) {
        printf("not ok - %s: invalid remote access unexpectedly succeeded\n",
               name);
        goto out;
    }
    if (strict_status && completion.status != IBV_WC_REM_ACCESS_ERR) {
        printf("not ok - %s: expected remote-access error, got %s (%d), "
               "vendor_err=0x%x\n", name,
               ibv_wc_status_str(completion.status), completion.status,
               completion.vendor_err);
        goto out;
    }
    __sync_synchronize();
    if (memcmp(server_before, server->buffer, server->buffer_size) != 0) {
        printf("not ok - %s: rejected operation still changed the remote MR\n",
               name);
        goto out;
    }
    printf("ok %u - %s rejected: completion=%s (%d) vendor_err=0x%x\n",
           sequence + 1, name, ibv_wc_status_str(completion.status),
           completion.status, completion.vendor_err);
    result = 0;

out:
    /* A protection error normally moves an RC QP into error. Each negative
     * case therefore owns and destroys its QP pair. */
    qp_pair_cleanup(&pair);
    return result;
}

int main(int argc, char **argv)
{
    struct options options;
    struct endpoint client;
    struct endpoint server;
    int parse_result;
    int failures = 0;
    int endpoints_ready = 0;

    memset(&client, 0, sizeof(client));
    memset(&server, 0, sizeof(server));
    parse_result = parse_options(argc, argv, &options);
    if (parse_result > 0) {
        return EXIT_SUCCESS;
    }
    if (parse_result < 0) {
        usage(stderr, argv[0]);
        return EXIT_FAILURE;
    }

    printf("TAP version 13\n1..4\n");
    if (endpoint_init(&client, "client", options.client_device,
                      options.client_port, options.client_gid_index,
                      IBV_ACCESS_LOCAL_WRITE) != 0 ||
        endpoint_init(&server, "server", options.server_device,
                      options.server_port, options.server_gid_index,
                      IBV_ACCESS_LOCAL_WRITE | IBV_ACCESS_REMOTE_WRITE |
                      IBV_ACCESS_REMOTE_READ) != 0) {
        failures = 1;
        goto out;
    }
    endpoints_ready = 1;

    if (run_positive_tests(&client, &server) != 0) {
        ++failures;
    }

    if (run_negative_test("bad RKey RDMA WRITE", 2,
                          (uintptr_t)server.buffer, 0,
                          &client, &server,
                          options.strict_negative_status) != 0) {
        ++failures;
    }

    if (run_negative_test("out-of-bounds RDMA WRITE", 3,
                          (uintptr_t)(server.buffer + server.buffer_size - 8),
                          server.mr->rkey, &client, &server,
                          options.strict_negative_status) != 0) {
        ++failures;
    }

out:
    endpoint_cleanup(&server);
    endpoint_cleanup(&client);
    if (!endpoints_ready) {
        fprintf(stderr, "self-test could not initialize both endpoints\n");
    }
    if (failures != 0) {
        fprintf(stderr, "FAIL: %d test group(s) failed\n", failures);
        return EXIT_FAILURE;
    }
    printf("PASS: PD/CQ/RC-QP/MR, WRITE, READ, bad-RKey, and bounds checks\n");
    return EXIT_SUCCESS;
}

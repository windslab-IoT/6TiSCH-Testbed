/*
 * TiSCHLab reference experiment: 6TiSCH (TSCH + RPL) data collection.
 *
 * Every non-root node periodically sends a UDP packet to the RPL root.
 * The packet carries the TSCH Absolute Slot Number (ASN) at send time, so
 * the root can compute the network latency in timeslots using the shared
 * TSCH clock (no host clock involved).
 *
 * All machine-readable output uses one line per record:
 *     TB:<TYPE> key=value key=value ...
 * The TiSCHLab analysis tool (analysis/analyze.py) parses these lines.
 *
 * Role selection (first match wins):
 *   1. compile-time  TB_ROOT=1                      -> always root
 *   2. deployment mapping (TB_DEPLOYMENT=1) and node_id == TB_ROOT_ID
 *   3. at run time through the Contiki-NG shell:  "rpl-set-root 1"
 *
 * SPDX-License-Identifier: BSD-3-Clause
 */
#include "contiki.h"
#include "contiki-net.h"
#include "net/routing/routing.h"
#include "net/mac/tsch/tsch.h"
#include "net/mac/tsch/tsch-queue.h"
#include "net/ipv6/simple-udp.h"
#include "net/ipv6/uip-ds6.h"
#include "net/ipv6/uip-ds6-nbr.h"
#include "net/ipv6/uip-sr.h"
#include "sys/node-id.h"
#include "sys/energest.h"
#include "lib/random.h"
#if ROUTING_CONF_RPL_LITE
#include "net/routing/rpl-lite/rpl.h"
#endif
#if BUILD_WITH_DEPLOYMENT
#include "services/deployment/deployment.h"
#endif

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

/*---------------------------------------------------------------------------*/
#ifndef TB_FW_NAME
#define TB_FW_NAME "tb-6tisch-collect"
#endif
#ifndef TB_FW_VERSION
#define TB_FW_VERSION "dev"
#endif
#ifndef TB_ROOT
#define TB_ROOT 0
#endif
#ifndef TB_ROOT_ID
#define TB_ROOT_ID 1
#endif
#ifndef TB_UDP_PORT
#define TB_UDP_PORT 5678
#endif
/* Mean send interval, seconds. Each period is jittered by +-25 %. */
#ifndef TB_SEND_INTERVAL
#define TB_SEND_INTERVAL 30
#endif
/* Period of the TB:STAT status line, seconds. */
#ifndef TB_STATS_PERIOD
#define TB_STATS_PERIOD 60
#endif
#ifndef BOARD_STRING
#define BOARD_STRING "unknown"
#endif

#define TB_MAGIC 0x31504254UL /* "TBP1" little endian */

/* Payload. Fields are copied with memcpy, so alignment does not matter. */
struct tb_msg {
  uint32_t magic;
  uint32_t seq;
  uint32_t asn_ls4b;
  uint16_t src_id;
  uint8_t asn_ms1b;
  uint8_t reserved;
};

static struct simple_udp_connection udp_conn;
static uint32_t tx_seq;
static uint8_t root_started;

PROCESS(tb_node_process, "TiSCHLab node");
AUTOSTART_PROCESSES(&tb_node_process);
/*---------------------------------------------------------------------------*/
static void
print_short_lladdr(const linkaddr_t *a)
{
  if(a == NULL) {
    printf("-");
  } else {
    printf("%02x%02x", a->u8[LINKADDR_SIZE - 2], a->u8[LINKADDR_SIZE - 1]);
  }
}
/*---------------------------------------------------------------------------*/
static uint16_t
id_from_ipaddr(const uip_ipaddr_t *addr)
{
#if BUILD_WITH_DEPLOYMENT
  uint16_t id = deployment_id_from_iid(addr);
  if(id != 0) {
    return id;
  }
#endif
  /* Same derivation as Contiki-NG's default node_id: last two bytes of IID */
  return ((uint16_t)addr->u8[14] << 8) | addr->u8[15];
}
/*---------------------------------------------------------------------------*/
static void
udp_rx_callback(struct simple_udp_connection *c,
                const uip_ipaddr_t *sender_addr, uint16_t sender_port,
                const uip_ipaddr_t *receiver_addr, uint16_t receiver_port,
                const uint8_t *data, uint16_t datalen)
{
  struct tb_msg msg;
  struct tsch_asn_t asn_tx;
  uint32_t lat_slots;
  uint8_t hops;

  if(datalen < sizeof(msg)) {
    printf("TB:BADPKT len=%u\n", datalen);
    return;
  }
  memcpy(&msg, data, sizeof(msg));
  if(msg.magic != TB_MAGIC) {
    printf("TB:BADPKT magic=%08" PRIx32 "\n", msg.magic);
    return;
  }
  TSCH_ASN_INIT(asn_tx, msg.asn_ms1b, msg.asn_ls4b);
  lat_slots = TSCH_ASN_DIFF(tsch_current_asn, asn_tx);
  /* Hop limit counts down at every forwarder; the sender uses cur_hop_limit */
  hops = (uint8_t)(uip_ds6_if.cur_hop_limit - UIP_IP_BUF->ttl + 1);

  printf("TB:RX src=%u seq=%" PRIu32 " asn_tx=%02x%08" PRIx32
         " asn_rx=%02x%08" PRIx32 " lat_slots=%" PRIu32 " hops=%u len=%u\n",
         msg.src_id ? msg.src_id : id_from_ipaddr(sender_addr),
         msg.seq, msg.asn_ms1b, msg.asn_ls4b,
         tsch_current_asn.ms1b, tsch_current_asn.ls4b,
         lat_slots, hops, datalen);
}
/*---------------------------------------------------------------------------*/
/* Energest counters are printed as raw ticks truncated to 32 bits (no 64-bit
 * division on the MCU). The analysis tool uses deltas modulo 2^32 and the
 * es= field (ticks per second) to convert them. */
static uint32_t
ticks32(uint64_t t)
{
  return (uint32_t)t;
}
/*---------------------------------------------------------------------------*/
static void
print_stats(void)
{
  const linkaddr_t *ts_addr = NULL;
  const linkaddr_t *parent_addr = NULL;
  unsigned rank = 0xffff;
  struct tsch_neighbor *ts;

  ts = tsch_queue_get_time_source();
  if(ts != NULL) {
    ts_addr = tsch_queue_get_nbr_address(ts);
  }
#if ROUTING_CONF_RPL_LITE
  if(curr_instance.used) {
    rank = curr_instance.dag.rank;
    if(curr_instance.dag.preferred_parent != NULL) {
      parent_addr = rpl_neighbor_get_lladdr(curr_instance.dag.preferred_parent);
    }
  }
#endif

  energest_flush();
  printf("TB:STAT id=%u assoc=%d coord=%d asn=%02x%08" PRIx32 " ts=",
         node_id, tsch_is_associated, tsch_is_coordinator,
         tsch_current_asn.ms1b, tsch_current_asn.ls4b);
  print_short_lladdr(ts_addr);
  printf(" parent=");
  print_short_lladdr(parent_addr);
  printf(" rank=%u reach=%d nbrs=%d tx_seq=%" PRIu32 " es=%lu"
         " cpu=%" PRIu32 " lpm=%" PRIu32 " deep=%" PRIu32
         " rx=%" PRIu32 " tx=%" PRIu32 " total=%" PRIu32 "\n",
         rank, NETSTACK_ROUTING.node_is_reachable(), uip_ds6_nbr_num(),
         tx_seq, (unsigned long)ENERGEST_SECOND,
         ticks32(energest_type_time(ENERGEST_TYPE_CPU)),
         ticks32(energest_type_time(ENERGEST_TYPE_LPM)),
         ticks32(energest_type_time(ENERGEST_TYPE_DEEP_LPM)),
         ticks32(energest_type_time(ENERGEST_TYPE_LISTEN)),
         ticks32(energest_type_time(ENERGEST_TYPE_TRANSMIT)),
         ticks32(ENERGEST_GET_TOTAL_TIME()));
}
/*---------------------------------------------------------------------------*/
static int
configured_as_root(void)
{
#if TB_ROOT
  return 1;
#elif BUILD_WITH_DEPLOYMENT
  return node_id == TB_ROOT_ID;
#else
  return 0;
#endif
}
/*---------------------------------------------------------------------------*/
static void
send_one(void)
{
  struct tb_msg msg;
  uip_ipaddr_t dest;

  if(NETSTACK_ROUTING.node_is_root()) {
    return;
  }
  if(!NETSTACK_ROUTING.node_is_reachable() ||
     !NETSTACK_ROUTING.get_root_ipaddr(&dest)) {
    printf("TB:NOROUTE seq=%" PRIu32 " assoc=%d\n", tx_seq + 1,
           tsch_is_associated);
    return;
  }
  tx_seq++;
  memset(&msg, 0, sizeof(msg));
  msg.magic = TB_MAGIC;
  msg.seq = tx_seq;
  msg.asn_ls4b = tsch_current_asn.ls4b;
  msg.asn_ms1b = tsch_current_asn.ms1b;
  msg.src_id = node_id;
  printf("TB:TX seq=%" PRIu32 " asn=%02x%08" PRIx32 " dst=", tx_seq,
         msg.asn_ms1b, msg.asn_ls4b);
  printf("%02x%02x\n", dest.u8[14], dest.u8[15]);
  simple_udp_sendto(&udp_conn, &msg, sizeof(msg), &dest);
}
/*---------------------------------------------------------------------------*/
static clock_time_t
jittered(clock_time_t base)
{
  /* base * [0.75, 1.25) */
  return base - base / 4 + (random_rand() % (base / 2 + 1));
}
/*---------------------------------------------------------------------------*/
PROCESS_THREAD(tb_node_process, ev, data)
{
  static struct etimer send_timer;
  static struct etimer stats_timer;
  static struct etimer root_poll;

  PROCESS_BEGIN();

  printf("TB:BOOT fw=%s ver=%s board=\"%s\" id=%u lladdr=", TB_FW_NAME,
         TB_FW_VERSION, BOARD_STRING, node_id);
  {
    int i;
    for(i = 0; i < LINKADDR_SIZE; i++) {
      printf("%02x", linkaddr_node_addr.u8[i]);
    }
  }
  printf(" root_cfg=%d send_s=%u stats_s=%u\n", configured_as_root(),
         TB_SEND_INTERVAL, TB_STATS_PERIOD);

  simple_udp_register(&udp_conn, TB_UDP_PORT, NULL, TB_UDP_PORT,
                      udp_rx_callback);

  if(configured_as_root()) {
    NETSTACK_ROUTING.root_start();
    root_started = 1;
    printf("TB:ROOT started=1\n");
  }
  NETSTACK_MAC.on();

  etimer_set(&send_timer, jittered(TB_SEND_INTERVAL * CLOCK_SECOND));
  etimer_set(&stats_timer, TB_STATS_PERIOD * CLOCK_SECOND);
  etimer_set(&root_poll, CLOCK_SECOND);

  while(1) {
    PROCESS_WAIT_EVENT_UNTIL(ev == PROCESS_EVENT_TIMER);
    if(data == &send_timer && etimer_expired(&send_timer)) {
      send_one();
      etimer_set(&send_timer, jittered(TB_SEND_INTERVAL * CLOCK_SECOND));
    } else if(data == &stats_timer && etimer_expired(&stats_timer)) {
      print_stats();
      etimer_reset(&stats_timer);
    } else if(data == &root_poll && etimer_expired(&root_poll)) {
      /* Report a role change made through the shell (rpl-set-root) */
      if(!root_started && NETSTACK_ROUTING.node_is_root()) {
        root_started = 1;
        printf("TB:ROOT started=1 via=shell\n");
      }
      etimer_reset(&root_poll);
    }
  }

  PROCESS_END();
}
/*---------------------------------------------------------------------------*/

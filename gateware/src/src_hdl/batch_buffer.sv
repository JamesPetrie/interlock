// batch_buffer — format-agnostic ping-pong packet store

module batch_buffer
  // import is what makes the eth_pkg dependency visible to Libero's
  // compile-order scanner; qualified references alone are not tracked
  import eth_pkg::*;
#(
  // Bank size in words: one bucket's records plus the reserved
  // one-max-entry tail (see the doc's sizing section).
  // Default 100 KB per bank: a full bucket of CANON_NUM_SLOT records of at
  // most MAX_ENTRY_WORDS each.
  parameter int unsigned BANK_WORDS    = (100 * 1024) / 4,
  // Grace period (time for last writes to finish after the tick)
  // Max ~1.5KB packet with at least 4B/cycle
  parameter int unsigned GRACE_PERIOD  = 512, // 375 with safety margin
  // Largest entry, in words
  parameter int unsigned MAX_ENTRY_WORDS = 1 + (eth_pkg::ETH_LEN_MAX + 3) / 4,
  // re-insert the empty swap beat on the output
  parameter bit OUTPUT_SWAP = 1
) (
  input  wire        clk,
  input  wire        rst_n,

  // AXI-Stream slave
  // (tuser = total byte length at beat #0, drop flag (bit 0) at tlast).
  // tkeep is unused: record geometry comes from the length prefix.
  input  wire        tvalid_s,
  output wire        tready_s,
  input  wire [31:0] tdata_s,
  input  wire [3:0]  tkeep_s,
  input  wire        tlast_s,
  input  wire [15:0] tuser_s,

  // AXI-Stream master
  // (tuser = total byte length at beat #0; bucket boundary = the standalone
  //  empty swap beat when OUTPUT_SWAP = 1)
  output wire        tvalid_m,
  input  wire        tready_m,
  output wire [31:0] tdata_m,
  output wire [3:0]  tkeep_m,
  output wire        tlast_m,
  output wire [15:0] tuser_m,

  // bank-swap tick and timer (single-cycle pulse)
  input wire         tick,
  input wire [31:0]  timer,   // used for grace period

  // Bucket release gating feature
  input wire  rd_gate_en_valid,   // release gate enable valid
  input wire  rd_gate_en,         // release gate enable value

  // Bucket retry feature: the issued bucket stays retained until
  // acknowledged; a request re-issues it from the start
  input wire  bkt_ack,            // done with the retained bucket (pulse)
  input wire  bkt_replay          // re-issue the retained bucket (pulse)
);

  // ------------------------------------------------------------------
  // Geometry
  // ------------------------------------------------------------------
  localparam int unsigned ADDR_W      = $clog2(BANK_WORDS);
  // Reserved tail of one max entry: a record ending here is not committed.
  localparam int unsigned SAFE_END    = BANK_WORDS - MAX_ENTRY_WORDS;

  typedef logic [ADDR_W-1:0] ptr_t;

  // ------------------------------------------------------------------
  // Bank storage — two independent banks. Fill writes one bank, drain reads
  // the other, so each infers a simple dual-port RAM.
  //
  // Note: Kept as two 1-D arrays, the equivalent 2-D array with a variable bank
  // index (mem[fill_sel][wr_ptr]) sends Synplify 2024.2's compiler into an
  // unbounded analysis blowup at production BANK_WORDS (hangs c_ver at 100%
  // CPU indefinitely; fine at toy sizes).
  // ------------------------------------------------------------------
  logic [31:0] mem0 [0:BANK_WORDS-1];
  logic [31:0] mem1 [0:BANK_WORDS-1];

  logic       fill_sel;  // always valid
  logic [1:0] drain_sel; // bit[1] is valid flag
  logic       first_tick_seen; // set at the first tick

  // ------------------------------------------------------------------
  // Fill — admit, prefix, stream, commit/abandon
  // ------------------------------------------------------------------
  typedef enum logic [1:0] { F_ADMIT, F_DATA } fill_state_t;
  fill_state_t fstate;

  ptr_t wr_ptr;   // speculative write position in the fill bank
  ptr_t wr_cmt;   // end of committed records in the fill bank

  wire in_delimiter = tvalid_s && tlast_s && (tkeep_s == '0);

  // F_ADMIT holds beat #0 for the one cycle the prefix write takes;
  // F_DATA consume a beat per cycle.
  assign tready_s = (fstate != F_ADMIT) || in_delimiter;
  wire in_handshake = tvalid_s && tready_s;
  wire in_drop      = tuser_s[0];          // drop flag, meaningful at tlast


  // ------------------------------------------------------------------
  // Drain — walk the frozen bank's records via the length prefixes
  // ------------------------------------------------------------------
  typedef enum logic [2:0] { D_IDLE, D_PFX_RD, D_PFX_LD, D_EMIT, D_SWAP } drain_state_t;
  drain_state_t dstate;

  ptr_t        rd_ptr;     // next word to read; leads the emitted beat by the read latency
  ptr_t        rd_limit;   // frozen committed pointer of the drain bank
  logic [31:0] rd_data;    // registered RAM read
  logic [15:0] rd_pkt_len;  // current record's length prefix
  ptr_t        rd_rec_end;  // next record's prefix = end of the current record
  logic        emit_first;  // set at a record's first beat, cleared once it leaves


  // AXI-Stream output register
  logic        tvalid_m_r, tlast_m_r;
  logic [31:0] tdata_m_r;
  logic [3:0]  tkeep_m_r;
  logic [15:0] tuser_m_r;
  assign tvalid_m = tvalid_m_r;
  assign tdata_m  = tdata_m_r;
  assign tkeep_m  = tkeep_m_r;
  assign tlast_m  = tlast_m_r;
  assign tuser_m  = tuser_m_r;

  wire out_free = !tvalid_m_r || tready_m;

  // By the last beat, rd_ptr has walked to the next record's prefix word —
  // which is exactly rd_rec_end, and (if it reaches the batch limit) batch_last.
  wire emit_last  = (rd_ptr == rd_rec_end);
  wire batch_last = (rd_ptr >= rd_limit);

  wire [3:0] last_keep = (rd_pkt_len[1:0] == 2'd1) ? 4'b0001
                       : (rd_pkt_len[1:0] == 2'd2) ? 4'b0011
                       : (rd_pkt_len[1:0] == 2'd3) ? 4'b0111
                       :                             4'b1111;

  // Bucket retry: once a drain starts, the bucket stays retained — the
  // banks stop swapping (fill discards its periods in place) and rd_limit
  // is preserved — until bkt_ack; bkt_replay re-walks it at a grace boundary.
  logic lock;          // set at drain start, released only at a tick after ack
  logic ack_pend;      // bkt_ack latched until the tick consumes it
  logic replay_pend;   // bkt_replay latched until a grace boundary consumes it

  // Read gate enable capture logic
  logic rd_gate_en_r;

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      rd_gate_en_r <= 1'b0;
    end else begin
      if (rd_gate_en_valid) begin
        rd_gate_en_r <= rd_gate_en;
      end
    end
  end

  // ------------------------------------------------------------------
  // Sequential
  // ------------------------------------------------------------------
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      fill_sel   <= 1'b0; // bank 0 (always valid)
      drain_sel  <= 2'b01; // invalid, bank 1
      first_tick_seen <= 1'b0;
      lock       <= 1'b0;
      ack_pend   <= 1'b0;
      replay_pend<= 1'b0;
      fstate     <= F_ADMIT;
      wr_ptr     <= '0;
      wr_cmt     <= '0;
      dstate     <= D_IDLE;
      rd_ptr     <= '0;
      rd_limit   <= '0;
      rd_data    <= '0;
      rd_pkt_len <= '0;
      rd_rec_end <= '0;
      emit_first <= 1'b0;
      tvalid_m_r <= 1'b0;
      tlast_m_r  <= 1'b0;
      tdata_m_r  <= '0;
      tkeep_m_r  <= '0;
      tuser_m_r  <= '0;
    end else begin
      // ---- output handshake: clear once the sink takes a beat ----
      if (tvalid_m_r && tready_m) begin
        tvalid_m_r <= 1'b0;
        tlast_m_r  <= 1'b0;
        tuser_m_r  <= '0;
      end

      // ============================== fill ==============================
      case (fstate)
        F_ADMIT: begin
          // inject the length prefix ahead of the packet's first word;
          // beat #0 waits out this cycle (tready_s low here)
          if (tvalid_s && !in_delimiter) begin
            if (fill_sel) mem1[wr_ptr] <= {16'h0, tuser_s};
            else          mem0[wr_ptr] <= {16'h0, tuser_s};
            wr_ptr <= wr_ptr + ptr_t'(1);
            fstate <= F_DATA;
          end
        end

        F_DATA: begin
          if (in_handshake) begin
            if (fill_sel) mem1[wr_ptr] <= tdata_s;
            else          mem0[wr_ptr] <= tdata_s;
            wr_ptr <= wr_ptr + ptr_t'(1);
            if (tlast_s) begin
              // commit the record — or abandon it on the drop flag
              // or when it overran into the reserved tail
              if (!in_drop && (wr_ptr < ptr_t'(SAFE_END))) begin
                wr_cmt <= wr_ptr + ptr_t'(1);
              end else begin
                wr_ptr <= wr_cmt;
              end
              fstate <= F_ADMIT;
            end
          end
        end

        default: fstate <= F_ADMIT;
      endcase

      // ============================== drain =============================
      // rd_ptr walks one word per advancing cycle, reading mem[rd_ptr] as it
      // goes (like wr_ptr on the fill side). The read doubles as a read-enable:
      // D_EMIT only steps when the sink takes the beat, so rd_data holds on a
      // stall and a single rd_ptr serves as both prefetch and re-read address.
      case (dstate)
        D_IDLE: begin

        end

        D_PFX_RD: begin
          // fetch the prefix word
          // TODO move the three bank reads (here, D_PFX_LD and D_EMIT) out of
          // this FSM block into an always_ff of their own (read enable +
          // rd_ptr, no async reset), so rd_data can map onto the RAM's output
          // register. Compare the synthesis RAM report before and after.
          rd_data <= drain_sel[1] ? (drain_sel[0] ? mem1[rd_ptr] : mem0[rd_ptr]) : '0;
          rd_ptr  <= rd_ptr + ptr_t'(1);
          dstate  <= D_PFX_LD;
        end

        D_PFX_LD: begin
          // rd_data holds the prefix
          rd_pkt_len <= rd_data[15:0];
          // latch the record end = this first-data address + the beat count
          rd_rec_end <= rd_ptr + ptr_t'((rd_data[15:0] + 16'd3) >> 2);
          // fetch the first data word
          emit_first <= 1'b1;
          rd_data    <= drain_sel[1] ? (drain_sel[0] ? mem1[rd_ptr] : mem0[rd_ptr]) : '0;
          rd_ptr     <= rd_ptr + ptr_t'(1);
          dstate     <= D_EMIT;
        end

        D_EMIT: begin
          if (out_free) begin
            // rd_data holds next data word
            // also handle first and last packet as needed
            emit_first <= 1'b0;
            tvalid_m_r <= 1'b1;
            tdata_m_r  <= rd_data;
            tkeep_m_r  <= emit_last ? last_keep : 4'b1111;
            tlast_m_r  <= emit_last;
            tuser_m_r  <= emit_first ? rd_pkt_len : 16'h0;
            // fetch the next data (could also be new prefix)
            rd_data    <= drain_sel[1] ? (drain_sel[0] ? mem1[rd_ptr] : mem0[rd_ptr]) : '0;
            rd_ptr     <= rd_ptr + ptr_t'(1);

            if (emit_last) begin
              // rd_ptr already reached the next record's prefix and the read
              // above fetched it, so skip straight to D_PFX_LD.
              if (batch_last) dstate <= OUTPUT_SWAP ? D_SWAP : D_IDLE;
              else            dstate <= D_PFX_LD;
            end
          end
        end

        D_SWAP: begin
          if (out_free) begin
            tvalid_m_r <= 1'b1;
            tkeep_m_r  <=   '0;
            tlast_m_r  <= 1'b1;
            dstate <= D_IDLE;
          end
        end

        default: dstate <= D_IDLE;   // D_IDLE: wait for the tick
      endcase

      // ====================== bucket retry bookkeeping ==================
      if (bkt_ack) begin
        ack_pend <= 1'b1;
      end
      if (bkt_replay) begin
        replay_pend <= 1'b1;
      end

      // =========================== bank swap ============================
      if (tick) begin
        // lock is released here rather than at the ack itself, so it only
        // ever changes at the tick: the delimiter and grace blocks below
        // read it directly and cannot fall out of lockstep with this swap.
        if (!lock || ack_pend) begin
          // Swap drain side but mark as invalid for now (for isolation)
          drain_sel[0] <= !drain_sel[0];
          lock         <= 1'b0;
          ack_pend     <= 1'b0;
        end
        drain_sel[1] <= 1'b0;
        rd_ptr       <= '0;   // fresh walk either way — a replay also rewinds here

        // Write side can only swap at the delimiter

        first_tick_seen <= 1'b1;
      end

      if (in_delimiter) begin
        if (!lock) begin
          // Swap fill side
          fill_sel <= !fill_sel;

          // Store final committed write index for reads
          rd_limit <= wr_cmt;
        end // held: stay in the bank and discard the period's traffic
        wr_ptr   <= '0;
        wr_cmt   <= '0;
      end

      if ( timer == (GRACE_PERIOD-1) ) begin
        // Start drain only after the grace period
        if (   (!lock && rd_limit != '0 && rd_gate_en_r) //    original release
            || ( lock && replay_pend ) ) begin           // or replay request
          drain_sel[1] <= 1'b1; // mark the drain bank selctor valid
          dstate       <= D_PFX_RD;
          lock         <= 1'b1;
          replay_pend  <= 1'b0;
        end else if (OUTPUT_SWAP && first_tick_seen) begin
          // empty bucket: still emit the trailing swap beat (except for grace #0)
          dstate <= D_SWAP;
        end
      end

    end
  end

endmodule

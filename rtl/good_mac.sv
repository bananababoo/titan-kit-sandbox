module good_mac #(
    parameter DATA_W = 16,
    parameter ACC_W  = 40
) (
    input  logic                     clk,
    input  logic                     rst_n,
    input  logic                     valid_in,
    input  logic                     ready_in,
    input  logic                     clear_acc,
    input  logic signed [DATA_W-1:0] a_in,
    input  logic signed [DATA_W-1:0] b_in,
    output logic                     ready_out,
    output logic                     valid_out,
    output logic signed [ACC_W-1:0]  acc_out
);
    localparam PROD_W = 2 * DATA_W;
    localparam EXT_W  = ACC_W - PROD_W;

    logic signed [PROD_W-1:0] a_ext;
    logic signed [PROD_W-1:0] b_ext;
    logic signed [PROD_W-1:0] prod_comb;
    logic signed [PROD_W-1:0] prod_q;
    logic                     stage1_valid_q;
    logic                     stage1_clear_q;
    logic signed [ACC_W-1:0]  prod_acc_ext;
    logic signed [ACC_W-1:0]  acc_q;
    logic                     valid_out_q;
    logic                     pipe_advance;

    assign pipe_advance = ready_in || !valid_out_q;
    assign ready_out    = pipe_advance;
    assign a_ext        = $signed({{DATA_W{a_in[DATA_W-1]}}, a_in});
    assign b_ext        = $signed({{DATA_W{b_in[DATA_W-1]}}, b_in});
    assign prod_comb    = a_ext * b_ext;
    assign prod_acc_ext = $signed({{EXT_W{prod_q[PROD_W-1]}}, prod_q});
    assign valid_out    = valid_out_q;
    assign acc_out      = acc_q;

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            prod_q         <= $signed({PROD_W{1'b0}});
            stage1_valid_q <= 1'b0;
            stage1_clear_q <= 1'b0;
            acc_q          <= $signed({ACC_W{1'b0}});
            valid_out_q    <= 1'b0;
        end else if (pipe_advance) begin
            if (valid_in) begin
                prod_q <= prod_comb;
            end
            stage1_valid_q <= valid_in;
            stage1_clear_q <= clear_acc;
            if (stage1_valid_q) begin
                if (stage1_clear_q) begin
                    acc_q <= prod_acc_ext;
                end else begin
                    acc_q <= acc_q + prod_acc_ext;
                end
            end
            valid_out_q <= stage1_valid_q;
        end
    end
endmodule

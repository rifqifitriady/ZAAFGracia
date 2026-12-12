use clap::Parser;

/// ZAAF Gracia API Gateway data plane.
#[derive(Parser)]
#[command(name = "gatewayd", version, about)]
struct Cli {}

fn main() {
    let _cli = Cli::parse();
}

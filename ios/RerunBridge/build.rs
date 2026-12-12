use std::{env, path::PathBuf};

fn main() {
    let ios = env::var("CARGO_CFG_TARGET_OS").unwrap() == "ios";
    let prefix = PathBuf::from(env::var(if ios { "AOM_IOS" } else { "CONDA_PREFIX" }).unwrap());
    println!("cargo:rerun-if-env-changed=AOM_IOS");
    println!("cargo:rerun-if-changed=src/depth.c");
    cc::Build::new().include(prefix.join("include")).file("src/depth.c").compile("depth");
    println!("cargo:rustc-link-search=native={}", prefix.join("lib").display());
    println!("cargo:rustc-link-lib={}aom", if ios { "static=" } else { "" });
    if !ios { println!("cargo:rustc-link-arg=-Wl,-rpath,{}", prefix.join("lib").display()); }
}

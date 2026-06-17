//! kani-mutation-gen — AST-based mutation generator for Rust, for use with the
//! kani_mutation_strength driver. Given a source file and a function name, it
//! parses the file with `syn`, walks that function's body, and emits one JSON
//! mutant per applicable site for a principled operator set:
//!
//!   ROR  relational-operator replacement   (<  <= > >= == !=)
//!   LCR  logical-connector replacement      (&& <-> ||)
//!   AOR  arithmetic-operator replacement     (+ - * / %)
//!   BOOL boolean-literal flip                (true <-> false)
//!   COND force an `if` guard true / false    (e.g. drop a rejection clause)
//!   SDL  statement deletion                  (drop a side-effecting statement)
//!
//! Mutants are span-based (exact byte range), so they apply without any
//! "substring occurs once" requirement. The driver runs each against the
//! function's covering proofs; the resulting killed/total is a real per-function
//! mutation score. Mutants that do not type-check are reported ERROR by the
//! driver and excluded from the score, so over-generation is safe.
//!
//!   kani-mutation-gen <file> <function>  > mutants.json
use proc_macro2::{LineColumn, Span};
use std::env;
use std::fs;
use syn::spanned::Spanned;
use syn::visit::{self, Visit};
use syn::{BinOp, Expr, ExprLit, ImplItem, Item, Lit, Stmt};

struct Src {
    text: String,
    line_starts: Vec<usize>,
}
impl Src {
    fn new(text: String) -> Self {
        let mut ls = vec![0usize];
        for (i, b) in text.bytes().enumerate() {
            if b == b'\n' {
                ls.push(i + 1);
            }
        }
        Src { text, line_starts: ls }
    }
    /// Convert a (1-based line, 0-based char column) location to a byte offset.
    fn byte(&self, lc: LineColumn) -> usize {
        let line_start = self.line_starts[lc.line - 1];
        let rest = &self.text[line_start..];
        let mut b = line_start;
        let mut col = 0usize;
        for ch in rest.chars() {
            if col == lc.column {
                break;
            }
            b += ch.len_utf8();
            col += 1;
        }
        b
    }
}

struct Mutant {
    start: usize,
    end: usize,
    original: String,
    replace: String,
    op: &'static str,
    line: usize,
}

struct Gen<'a> {
    src: &'a Src,
    mutants: Vec<Mutant>,
}
impl<'a> Gen<'a> {
    fn push(&mut self, span: Span, replace: String, op: &'static str) {
        let start = self.src.byte(span.start());
        let end = self.src.byte(span.end());
        if start >= end {
            return;
        }
        let original = self.src.text[start..end].to_string();
        if original == replace {
            return;
        }
        self.mutants.push(Mutant {
            start,
            end,
            original,
            replace,
            op,
            line: span.start().line,
        });
    }
}

fn ror_alts(op: &BinOp) -> Option<Vec<&'static str>> {
    use BinOp::*;
    Some(match op {
        Lt(_) => vec!["<=", ">", ">=", "==", "!="],
        Le(_) => vec!["<", ">", ">=", "==", "!="],
        Gt(_) => vec![">=", "<", "<=", "==", "!="],
        Ge(_) => vec![">", "<", "<=", "==", "!="],
        Eq(_) => vec!["!="],
        Ne(_) => vec!["=="],
        _ => return None,
    })
}
fn aor_alts(op: &BinOp) -> Option<Vec<&'static str>> {
    use BinOp::*;
    Some(match op {
        Add(_) => vec!["-", "*"],
        Sub(_) => vec!["+"],
        Mul(_) => vec!["+", "/"],
        Div(_) => vec!["*"],
        Rem(_) => vec!["/"],
        _ => return None,
    })
}

impl<'a, 'ast> Visit<'ast> for Gen<'a> {
    fn visit_expr(&mut self, e: &'ast Expr) {
        if let Expr::Binary(b) = e {
            let sp = b.op.span();
            if let Some(alts) = ror_alts(&b.op) {
                for a in alts {
                    self.push(sp, a.to_string(), "ROR");
                }
            } else if matches!(b.op, BinOp::And(_)) {
                self.push(sp, "||".to_string(), "LCR");
            } else if matches!(b.op, BinOp::Or(_)) {
                self.push(sp, "&&".to_string(), "LCR");
            } else if let Some(alts) = aor_alts(&b.op) {
                for a in alts {
                    self.push(sp, a.to_string(), "AOR");
                }
            }
        }
        if let Expr::Lit(ExprLit { lit: Lit::Bool(lb), .. }) = e {
            self.push(lb.span, (!lb.value).to_string(), "BOOL");
        }
        // COND: force an `if` guard true/false. `if bad { return Err(..) } -> if false`
        // tests whether any proof pins that rejection. Skip `if let` (no boolean
        // condition) and `if true`/`if false` (a BOOL mutant already covers it).
        if let Expr::If(ife) = e {
            let is_let = matches!(&*ife.cond, Expr::Let(_));
            let is_bool_lit = matches!(&*ife.cond, Expr::Lit(ExprLit { lit: Lit::Bool(_), .. }));
            if !is_let && !is_bool_lit {
                let sp = ife.cond.span();
                self.push(sp, "false".to_string(), "COND");
                self.push(sp, "true".to_string(), "COND");
            }
        }
        visit::visit_expr(self, e);
    }
    fn visit_block(&mut self, blk: &'ast syn::Block) {
        for st in &blk.stmts {
            if let Stmt::Expr(expr, Some(_)) = st {
                let deletable = matches!(
                    expr,
                    Expr::Assign(_) | Expr::MethodCall(_) | Expr::Call(_) | Expr::Macro(_)
                );
                if deletable {
                    self.push(st.span(), String::new(), "SDL");
                }
            }
        }
        visit::visit_block(self, blk);
    }
}

/// Walk every item, mutating the body of each function named `name`. Returns the
/// number of matching functions found (0 means the name was misspelled / absent).
fn gen_for(items: &[Item], name: &str, g: &mut Gen) -> usize {
    let mut found = 0;
    for item in items {
        match item {
            Item::Fn(f) if f.sig.ident == name => {
                g.visit_block(&f.block);
                found += 1;
            }
            Item::Impl(im) => {
                for ii in &im.items {
                    if let ImplItem::Fn(m) = ii {
                        if m.sig.ident == name {
                            g.visit_block(&m.block);
                            found += 1;
                        }
                    }
                }
            }
            Item::Mod(m) => {
                if let Some((_, inner)) = &m.content {
                    found += gen_for(inner, name, g);
                }
            }
            _ => {}
        }
    }
    found
}

fn json_str(s: &str) -> String {
    let mut o = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => o.push_str("\\\""),
            '\\' => o.push_str("\\\\"),
            '\n' => o.push_str("\\n"),
            '\t' => o.push_str("\\t"),
            '\r' => o.push_str("\\r"),
            c => o.push(c),
        }
    }
    o.push('"');
    o
}

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() < 3 {
        eprintln!("usage: kani-mutation-gen <file> <function> [proof ...]");
        std::process::exit(2);
    }
    let file = &args[1];
    let func = &args[2];
    let proofs: Vec<String> = args[3..].to_vec();
    let text = fs::read_to_string(file).expect("read file");
    let ast = syn::parse_file(&text).expect("parse file");
    let src = Src::new(text);
    let mut g = Gen { src: &src, mutants: vec![] };
    if gen_for(&ast.items, func, &mut g) == 0 {
        eprintln!("error: no function named `{func}` found in {file}");
        std::process::exit(3);
    }

    let proofs_json: Vec<String> = proofs.iter().map(|p| json_str(p)).collect();
    let proofs_arr = format!("[{}]", proofs_json.join(","));
    print!("[");
    for (i, m) in g.mutants.iter().enumerate() {
        if i > 0 {
            print!(",");
        }
        print!(
            "\n {{\"id\":\"{f}__{op}__L{ln}__{i}\",\"target\":\"{f}\",\"file\":\"{file}\",\
             \"span\":[{s},{e}],\"original\":{orig},\"replace\":{rep},\"op\":\"{op}\",\
             \"line\":{ln},\"proofs\":{pf}}}",
            f = func, op = m.op, ln = m.line, i = i, file = file, s = m.start, e = m.end,
            orig = json_str(&m.original), rep = json_str(&m.replace), pf = proofs_arr
        );
    }
    println!("\n]");
    eprintln!("generated {} mutants for {}", g.mutants.len(), func);
}

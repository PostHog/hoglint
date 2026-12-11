//! The shape of the one argument a watched call gets inside a function, when the function hands
//! it a value it was handed (D221):
//!
//! ```python
//! def _load_source(module_path):
//!     importlib.import_module(module_path)
//!
//! def get_config_for_source(source):
//!     importlib.import_module(_config_module_name(source))
//!
//! def load_vendor(name):
//!     importlib.import_module(f"products.shop.vendors.{name}.source")
//! ```
//!
//! The walk keeps each literal text, and a null for each hidden piece: a parameter of the
//! function that the function binds nowhere else, or a call whose positional arguments are all
//! such parameters. The link reads the shape only at a call of a loader in a function the config
//! declares as a registry's loader, and checks it against the registry's files.
//!
//! No shape for anything else: a local, a module-level name, an attribute, a subscript, a
//! keyword or second argument (a `package=` makes a relative name), an f-string field with a
//! conversion or a format spec, a star import in the function, and a call in a lambda or a
//! comprehension.

use crate::loops::rebinds;
use ruff_python_ast::{self as ast, Expr, InterpolatedStringElement};

/// The shape of a watched call's argument inside `function`, each literal text and a null per
/// hidden piece, adjacent texts merged; None unless the call has exactly one positional argument
/// and no keyword, and the argument has a hidden piece.
pub(crate) fn member_shape(
    function: &ast::StmtFunctionDef,
    call: &ast::ExprCall,
    defs: &crate::defs::DefTable<'_>,
) -> Option<Vec<Option<String>>> {
    let [argument] = &call.arguments.args[..] else {
        return None;
    };
    if !call.arguments.keywords.is_empty() {
        return None;
    }
    let pieces = pieces(function, argument, defs)?;
    let mut shape: Vec<Option<String>> = Vec::new();
    for piece in pieces {
        match (shape.last_mut(), piece) {
            (Some(Some(text)), Some(more)) => text.push_str(&more),
            (_, piece) => shape.push(piece),
        }
    }
    shape.iter().any(Option::is_none).then_some(shape)
}

/// The pieces of a value: a string literal, an f-string, `+` of these, or a hidden piece.
fn pieces(
    function: &ast::StmtFunctionDef,
    value: &Expr,
    defs: &crate::defs::DefTable<'_>,
) -> Option<Vec<Option<String>>> {
    match value {
        Expr::StringLiteral(literal) => Some(vec![Some(literal.value.to_str().to_string())]),
        Expr::BinOp(binop) if binop.op == ast::Operator::Add => {
            let mut out = pieces(function, &binop.left, defs)?;
            out.extend(pieces(function, &binop.right, defs)?);
            Some(out)
        }
        Expr::FString(fstring) => {
            let mut out = Vec::new();
            for part in &fstring.value {
                let elements = match part {
                    ast::FStringPartRef::Literal(literal) => {
                        out.push(Some(literal.value.to_string()));
                        continue;
                    }
                    ast::FStringPartRef::FString(fs) => &fs.elements,
                };
                for element in elements {
                    match element {
                        InterpolatedStringElement::Literal(literal) => {
                            out.push(Some(literal.value.to_string()));
                        }
                        InterpolatedStringElement::Interpolation(field) => {
                            let plain = field.conversion == ast::ConversionFlag::None
                                && field.format_spec.is_none()
                                && field.debug_text.is_none();
                            if !plain || !handed(function, &field.expression, defs) {
                                return None;
                            }
                            out.push(None);
                        }
                    }
                }
            }
            Some(out)
        }
        value if handed(function, value, defs) => Some(vec![None]),
        _ => None,
    }
}

/// Whether a value is one the function is handed: a parameter it binds nowhere else, or a call
/// of a name or an attribute chain whose positional arguments are all such parameters.
fn handed(function: &ast::StmtFunctionDef, value: &Expr, defs: &crate::defs::DefTable<'_>) -> bool {
    match value {
        Expr::Name(name) => {
            let name = name.id.as_str();
            let parameter = function
                .parameters
                .iter()
                .any(|p| p.name().as_str() == name);
            parameter && !rebinds(&function.body, name, defs)
        }
        Expr::Call(call) => {
            matches!(&*call.func, Expr::Name(_) | Expr::Attribute(_))
                && call.arguments.keywords.is_empty()
                && !call.arguments.args.is_empty()
                && call.arguments.args.iter().all(|argument| {
                    matches!(argument, Expr::Name(_)) && handed(function, argument, defs)
                })
        }
        _ => false,
    }
}

"""Original, template-generated elementary curriculum; variants share a split.

Template counts are reported: 1,000 rows must not be mistaken for 1,000 independent
proof strategies. New heldout families exclude the pilot's test constructions.
"""
import hashlib
from build_curriculum import statement_key


def curriculum(reserved=frozenset()):
    rows = []
    def family(name, templates, proof, split='train'):
        for statement in templates:
            rows.append(dict(id=f'{name}_{sum(r["family"] == name for r in rows)+1}',
                             family=name, split=split, statement=statement, proof=proof))
    atoms = ['P', 'Q', 'R', '(P ∧ Q)', '(P ∨ Q)', '(P → Q)', '(¬ P)', '(Q ∧ R)', '(Q ∨ R)', '(P ↔ R)']
    logic = {
        'logic_and_commute': '({a} ∧ (P → R)) ↔ ((P → R) ∧ {a})',
        'logic_or_commute': '({a} ∨ (P → R)) ↔ ((P → R) ∨ {a})',
        'logic_and_distribute': '({a} ∧ (Q ∨ R)) ↔ (({a} ∧ Q) ∨ ({a} ∧ R))',
        'logic_or_distribute': '({a} ∨ (Q ∧ R)) ↔ (({a} ∨ Q) ∧ ({a} ∨ R))',
        'logic_double_negation': '(¬ ¬ {a}) ↔ {a}',
        'logic_contraposition': '({a} → Q) ↔ (¬ Q → ¬ {a})',
        'logic_curry': '({a} ∧ Q → R) ↔ ({a} → Q → R)',
        'logic_demorgan_and': '(¬ ({a} ∧ Q)) ↔ (¬ {a} ∨ ¬ Q)',
        'logic_demorgan_or': '(¬ ({a} ∨ Q)) ↔ (¬ {a} ∧ ¬ Q)',
        'logic_implication_or': '({a} → Q) ↔ (¬ {a} ∨ Q)',
    }
    for name, template in logic.items():
        family(name, ['∀ P Q R : Prop, '+template.format(a=a) for a in atoms], 'by\n  intro P Q R\n  classical\n  tauto')
    expressions = ['x', 'y', 'z', 'x + y', 'x - y', 'x * y', 'x ^ 2', 'x + y + z', 'x * y + z', 'x ^ 2 + y ^ 2']
    algebra = {
        'ring_binomial_square': '({a} + y)^2 = ({a})^2 + 2 * ({a}) * y + y^2',
        'ring_difference_square': '({a} - y)^2 = ({a})^2 - 2 * ({a}) * y + y^2',
        'ring_sum_cubes': '({a})^3 + y^3 = (({a}) + y) * (({a})^2 - ({a})*y + y^2)',
        'ring_diff_cubes': '({a})^3 - y^3 = (({a}) - y) * (({a})^2 + ({a})*y + y^2)',
        'ring_binomial_cube': '({a}+y)^3 = ({a})^3 + 3*({a})^2*y + 3*({a})*y^2 + y^3',
        'ring_distribute': '({a})*(y+z) = ({a})*y + ({a})*z',
        'ring_factor': '({a})*y + ({a})*z + ({a}) = ({a})*(y+z+1)',
        'ring_sub_cancel': '({a}) + y - y = ({a})',
        'ring_double': '({a}) + ({a}) = 2*({a})',
        'ring_triple': '({a}) + ({a}) + ({a}) = 3*({a})',
        'ring_neg_product': '(-({a})) * (-y) = ({a})*y',
        'ring_symmetric_sum': '({a})*(y+z) + y*(z+({a})) + z*(({a})+y) = 2*(({a})*y+y*z+z*({a}))',
    }
    for name, template in algebra.items():
        family(name, ['∀ x y z : ℝ, '+template.format(a=a) for a in expressions], 'by\n  intro x y z\n  ring')
    ordered = {
        'linear_add_bound': '∀ x y : ℤ, x ≤ y → x + {k} ≤ y + {k}',
        'linear_strict_bound': '∀ x y : ℤ, x < y → x + {k} < y + {k}',
        'linear_cancel_bound': '∀ x y : ℤ, x + {k} ≤ y + {k} → x ≤ y',
        'linear_two_bounds': '∀ x y z : ℤ, x ≤ y → y + {k} ≤ z → x + {k} ≤ z',
        'linear_nat_sub': '∀ n : ℕ, n - {k} ≤ n',
        'linear_nat_self': '∀ n : ℕ, n ≤ n + {k}',
        'linear_nat_positive': '∀ n : ℕ, 0 < n + {k}',
        'linear_nat_succ_bound': '∀ n m : ℕ, n < m → n + {k} ≤ m + {j}',
        'linear_int_negation': '∀ n m : ℤ, n + {k} ≤ m → -m ≤ -n - {k}',
        'linear_nat_sub_add': '∀ n : ℕ, {k} ≤ n → n - {k} + {k} = n',
    }
    for name, template in ordered.items():
        family(name, [template.format(k=k,j=k-1) for k in range(1,11)], 'by\n  omega')
    for name, template in {
        'positive_even_power': '0 ≤ ({a})^2',
        'positive_square_sum': '0 ≤ ({a})^2 + y^2',
        'positive_square_plus_one': '0 < ({a})^2 + 1',
        'positive_square_product': '0 ≤ ({a})^2 * y^2',
    }.items():
        family(name, ['∀ x y z : ℝ, '+template.format(a=a) for a in expressions], 'by\n  intro x y z\n  positivity')
    lists = ['xs','ys','zs','xs ++ ys','ys ++ xs','xs.reverse','ys.reverse','xs ++ zs','xs ++ ys ++ zs','xs.reverse ++ ys']
    for name, template in {
        'list_nil_append': '[] ++ ({a}) = ({a})',
        'list_append_nil': '({a}) ++ [] = ({a})',
        'list_append_association': '(({a}) ++ ys) ++ zs = ({a}) ++ (ys ++ zs)',
        'list_reverse_involution': '({a}).reverse.reverse = ({a})',
        'list_reverse_distribution': '(({a}) ++ ys).reverse = ys.reverse ++ ({a}).reverse',
        'list_map_identity': '({a}).map (fun n => n) = ({a})',
        'list_map_distribution': '(({a}) ++ ys).map Nat.succ = ({a}).map Nat.succ ++ ys.map Nat.succ',
    }.items():
        family(name, ['∀ xs ys zs : List ℕ, '+template.format(a=a) for a in lists], 'by\n  intro xs ys zs\n  simp [List.append_assoc]')
    sets = ['s','t','u','s ∩ t','s ∪ t','s ∩ u','s ∪ u','t ∩ u','t ∪ u','s ∩ (t ∪ u)']
    for name, template in {
        'set_inter_commute': '({a}) ∩ t = t ∩ ({a})',
        'set_union_commute': '({a}) ∪ t = t ∪ ({a})',
        'set_inter_assoc': '(({a}) ∩ t) ∩ u = ({a}) ∩ (t ∩ u)',
        'set_union_assoc': '(({a}) ∪ t) ∪ u = ({a}) ∪ (t ∪ u)',
        'set_inter_distribute': '({a}) ∩ (t ∪ u) = (({a}) ∩ t) ∪ (({a}) ∩ u)',
        'set_union_distribute': '({a}) ∪ (t ∩ u) = (({a}) ∪ t) ∩ (({a}) ∪ u)',
        'set_inter_univ': '({a}) ∩ Set.univ = ({a})',
        'set_union_empty': '({a}) ∪ ∅ = ({a})',
    }.items():
        family(name, ['∀ s t u : Set ℕ, '+template.format(a=a) for a in sets], 'by\n  intro s t u\n  ext x\n  aesop')
    # Unseen construction families for development and final evaluation.
    for split, specs in {
        'validation': [
            ('val_linear_average', '∀ x y : ℝ, x ≤ {k} → y ≤ {k} → x+y ≤ 2*{k}', 'intro x y hx hy\nlinarith'),
            ('val_ring_fourth', '∀ x : ℝ, (x^{k})^2 = x^({k}*2)', 'intro x\nring'),
            ('val_logic_absorption', '∀ P Q R : Prop, ({a}) ∧ (({a}) ∨ Q) ↔ ({a})', 'intro P Q R\ntauto'),
            ('val_list_length_reverse', '∀ xs ys zs : List ℕ, ({ls}).reverse.length = ({ls}).length', 'intro xs ys zs\nsimp [Nat.add_comm]'),
            ('val_set_absorption', '∀ s t u : Set ℕ, ({st}) ∩ (({st}) ∪ t) = ({st})', 'intro s t u\next x\naesop'),
            ('val_nat_div_bound', '∀ n : ℕ, n / {k} ≤ n', 'intro n\nomega'),
        ],
        'test': [
            ('test_ring_difference_product', '∀ x y : ℝ, (x^{k}+y)*(x^{k}-y) = x^(2*{k})-y^2', 'intro x y\nring'),
            ('test_linear_sum_lower', '∀ x y : ℤ, {k} ≤ x → {k} ≤ y → 2*{k} ≤ x+y', 'omega'),
            ('test_logic_export_or', '∀ P Q R : Prop, (({a}) ∨ Q → R) ↔ ((({a}) → R) ∧ (Q → R))', 'intro P Q R\ntauto'),
            ('test_list_map_length', '∀ xs ys zs : List ℕ, (({ls}).map Nat.succ).length = ({ls}).length', 'intro xs ys zs\nsimp'),
            ('test_set_diff_membership', '∀ s t u : Set ℕ, ∀ x, x ∈ ({st}) \\ t ↔ x ∈ ({st}) ∧ x ∉ t', 'intro s t u x\nrfl'),
            ('test_positive_even_sum', '∀ x y : ℝ, 0 < x^2 + y^2 + {k}', 'intro x y\npositivity'),
        ],
    }.items():
        for name, template, proof in specs:
            # Set difference notation uses a backslash forbidden by the production
            # fragment checker; express it with Set.diff instead.
            template = template.replace('({st}) \\ t', 'Set.diff ({st}) t')
            family(name, [template.format(k=k,a=atoms[k-1],ls=lists[k-1],st=sets[k-1]) for k in range(1,5)], 'by\n  '+proof.replace('\n','\n  '), split)
    # Take a balanced 500 statements across all training families.
    train = [r for r in rows if r['split']=='train' and statement_key(r['statement']) not in reserved]
    names = sorted({r['family'] for r in train})
    train = [r for i in range(10) for name in names for r in [x for x in train if x['family']==name][i:i+1]][:500]
    return train + [r for r in rows if r['split']!='train']

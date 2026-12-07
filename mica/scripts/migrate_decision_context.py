"""Extend a mainline or independently trained Mica and preserve its Adam history."""
import argparse
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from decision_context import CARD_EXTENSION, DecisionContext
from policy import Adapter, Policy, decision_schema, model_tensor_hash, parent_policy_hash, torch
from torch import nn


def migrate(parent_path, source_path, dest):
    parent = torch.load(parent_path, map_location='cpu', weights_only=True)
    ck = torch.load(source_path, map_location='cpu', weights_only=True)
    actor = Policy(parent)
    if ('decision_context' in parent['contract'] or ck['parent'] != actor.parent_hash or
            ck['stage'] != 'ppo' or model_tensor_hash(ck['adapter']) != ck['adapter_sha256']):
        raise ValueError('Expected an unmodified matching v1.3 parent and PPO checkpoint')
    model = Adapter.restored(actor.coefficients, ck['adapter'])
    trunk = model.trunk
    if trunk.config.card_dim != 54 or trunk.config.hidden_dim != 416:
        raise ValueError('Expected the 5M v1.3 card and memory widths')
    opt = torch.optim.Adam(model.parameters())
    opt.load_state_dict(ck['optimizer'])
    old = trunk.card_encoder[0]
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(49857)
        new = nn.Linear(old.in_features + CARD_EXTENSION, old.out_features)
        with torch.no_grad():
            new.weight.zero_()
            new.weight[:, :old.in_features].copy_(old.weight)
        new.bias = old.bias
        trunk.card_encoder[0] = new
        trunk.config = replace(trunk.config, card_dim=trunk.config.card_dim+CARD_EXTENSION)
        model.decision_context = DecisionContext(model)
    params = opt.param_groups[0]['params']
    slot = next(i for i,p in enumerate(params) if p is old.weight)
    params[slot] = new.weight
    moments = opt.state.pop(old.weight)
    for key, value in list(moments.items()):
        if key != 'step':
            if value.shape != old.weight.shape:
                raise ValueError('Unexpected Adam moment')
            expanded = torch.zeros_like(new.weight)
            expanded[:, :old.in_features] = value
            moments[key] = expanded
    opt.state[new.weight] = moments
    params.extend(model.decision_context.parameters())
    parent['contract'] = dict(parent['contract'], decision_context=decision_schema())
    parent['policy_sha256'] = parent_policy_hash(parent)
    weights = model.state_dict()
    ck.update(parent=parent['policy_sha256'], adapter=weights, adapter_sha256=model_tensor_hash(weights),
              optimizer=opt.state_dict())
    if dest.exists():
        raise FileExistsError(dest)
    dest.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        folder = Path(tmp)/'pair'
        folder.mkdir()
        torch.save(parent,folder/'parent.pt')
        torch.save(ck,folder/'actor.pt')
        check = torch.load(folder/'actor.pt',map_location='cpu',weights_only=True)
        assert model_tensor_hash(check['adapter']) == ck['adapter_sha256']
        restored = Adapter.restored(actor.coefficients, check['adapter'])
        torch.optim.Adam(restored.parameters()).load_state_dict(check['optimizer'])
        os.rename(folder,dest)
    return sum(p.numel() for p in model.parameters() if p.requires_grad)


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    for key in ('parent', 'source', 'destination'):
        args.add_argument(key,type=Path)
    a=args.parse_args()
    torch.set_num_threads(1)
    print(migrate(a.parent,a.source,a.destination))

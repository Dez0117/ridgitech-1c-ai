from ._models import BalanceArguments as Arguments


async def execute(runtime, args: Arguments):
    return await runtime.business("get_supplier_balances", args.model_dump(mode="json"))

"""
主程序 - 车辆订单匹配优化系统
"""
from data_generator import generate_data, debug_print_data
from optimizer import screen_V_prime, optimize_batch


if __name__ == "__main__":
    print("="*60)
    print("🚀 车辆订单匹配优化系统 - 启动")
    print("="*60)
    
    print("\n📡 正在从API获取数据...")
    O, V = generate_data()
    
    debug_print_data(O, V)
    
    print("\n" + "="*60)
    print("🔍 第一层筛选: 人等车规定")
    print("="*60)
    V_prime, feasible_pairs, direction_scores, eta_cache = screen_V_prime(O, V)
    
    print("\n" + "="*60)
    print(f"📋 筛选结果: {len(V_prime)}/{len(V)} 辆车有可接订单")
    if V_prime:
        print(f"可用车辆ID: {[v['id'] for v in V_prime]}")
    print("="*60)
    
    if not V_prime:
        print("\n⚠️  警告: 没有车辆能接任何订单!")
        print("\n💡 可能原因:")
        print("  1. 所有车辆距离所有订单都太远")
        print("  2. 时间窗参数设置过严")
    else:
        status, results = optimize_batch(O, V_prime, feasible_pairs, direction_scores, eta_cache)
        
        print("\n" + "="*60)
        print("🎉 优化完成!")
        print("="*60)
        print(f"✅ 求解状态: {status}")
        print(f"📊 匹配数量: {len(results)}/{len(O)}")
        print(f"📈 匹配率: {len(results)/len(O)*100:.1f}%")
        
        if results:
            print(f"\n📝 匹配详情:")
            for order_id, info in results.items():
                print(f"  订单{order_id} → 车辆{info['vehicle']}")
        
        print("\n" + "="*60)
        print("✨ 程序执行完毕")
        print("="*60)

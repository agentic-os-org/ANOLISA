/* param_module - Kernel Module with Parameters for Alinux4 */
#include <linux/errno.h>
#include <linux/init.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/kernel.h>

#define MAX_REPEAT_COUNT 100

/* Module parameters */
static char *greeting = "Hello";
static int repeat_count = 1;

static int repeat_count_set(const char *val, const struct kernel_param *kp)
{
    int parsed, ret;

    if (!val)
        return -EINVAL;
    ret = kstrtoint(val, 0, &parsed);
    if (ret)
        return ret;
    if (parsed < 0 || parsed > MAX_REPEAT_COUNT)
        return -EINVAL;
    *(int *)kp->arg = parsed;
    return 0;
}

static const struct kernel_param_ops repeat_count_ops = {
    .set = repeat_count_set,
    .get = param_get_int,
};

module_param(greeting, charp, 0644);
MODULE_PARM_DESC(greeting, "A string to display (default: Hello)");

module_param_cb(repeat_count, &repeat_count_ops, &repeat_count, 0644);
MODULE_PARM_DESC(repeat_count, "Number of times to repeat the greeting (0-100, default: 1)");

MODULE_LICENSE("GPL");
MODULE_AUTHOR("Alinux4 Kernel Dev");
MODULE_DESCRIPTION("param_module: A kernel module with parameters for alnx4");
MODULE_VERSION("0.1");

static int __init param_module_init(void)
{
    int i;
    const char *msg;

    if (repeat_count < 0 || repeat_count > MAX_REPEAT_COUNT) {
        printk(KERN_ERR "param_module: repeat_count out of range (0-%d): %d\n",
               MAX_REPEAT_COUNT, repeat_count);
        return -EINVAL;
    }

    msg = greeting ? greeting : "";
    printk(KERN_INFO "param_module: Module loaded (alnx4)\n");
    printk(KERN_INFO "param_module: Parameters:\n");
    printk(KERN_INFO "param_module:   greeting = %s\n", msg);
    printk(KERN_INFO "param_module:   repeat_count = %d\n", repeat_count);
    
    for (i = 0; i < repeat_count; i++) {
        printk(KERN_INFO "param_module: [%d/%d] %s, Alinux4 Kernel!\n", 
               i + 1, repeat_count, msg);
    }
    
    return 0;
}

static void __exit param_module_exit(void)
{
    printk(KERN_INFO "param_module: Module unloaded\n");
    printk(KERN_INFO "param_module: Goodbye!\n");
}

module_init(param_module_init);
module_exit(param_module_exit);
